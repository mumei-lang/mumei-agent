"""Live-backend measurement pre-registration validation (#1568).

Design/config artifact validation ONLY — this module never executes a live
measurement, never touches the network, and never reads credentials. A live
measurement may run only when every go/no-go prerequisite is affirmed and
the user explicitly approves network/cost use, outside CI.

The artifact pins what must be declared before any live run is interpretable:
backend/model disclosure at the level safe to publish, cost and attempt
limits, malformed/backend-failure classification, redaction rules, output
provenance, and the negative-results publication policy.
"""
from __future__ import annotations

SCHEMA = "mumei-agent.live-backend-measurement-preregistration/v1"

BACKEND_KINDS = frozenset({"llm"})
STOP_POLICIES = frozenset({"single_step", "fixed_bound"})

# What is and is not evidence — verbatim honesty boundary, consistent with
# the deterministic measurement slices (#1558 vocabulary).
HONESTY_BOUNDARY = (
    "live LLM output is untrusted draft bytes only — never evidence, approval, correctness, "
    "adequacy, defect proof, detection, rejection, or semantic equivalence; routing to review "
    "is not detection; no acceptance-rate target is a gate"
)

REDACTION_RULES = (
    "endpoint URLs are printed without userinfo, query, or fragment",
    "no credential values appear in any artifact, log, prompt echo, report, or error message — only whether a credential is set",
    "prompt contents are never logged verbatim unless the run is explicitly designated inspectable and the inputs contain no secrets",
    "backend responses are recorded as digests plus classification, never as raw text containing potentially sensitive content",
    "checkout-local paths are redacted from anything model-bound or published",
)


def validate_live_preregistration(config: object) -> list[str]:
    """Fail-closed validation: incomplete disclosure, missing cost controls,
    or weakened redaction/negative-results policy is structural failure."""
    problems: list[str] = []
    if not isinstance(config, dict):
        return ["config is not an object"]
    if config.get("schema") != SCHEMA:
        problems.append(f"schema must be {SCHEMA}")

    backend = config.get("backend")
    if not isinstance(backend, dict):
        problems.append("backend disclosure block missing")
    else:
        if backend.get("kind") != "llm":
            problems.append("live pre-registration requires backend.kind llm — deterministic backends use the deterministic pre-registration")
        for field in ("provider", "model"):
            if not isinstance(backend.get(field), str) or not backend.get(field):
                problems.append(f"backend.{field} identity disclosure required at the level safe to publish")
        if backend.get("network_used") is not True:
            problems.append("live backend must honestly declare network_used true")
        endpoint = backend.get("endpoint_disclosure")
        if endpoint is not None:
            if not isinstance(endpoint, str):
                problems.append("endpoint_disclosure must be a string when present")
            elif any(part in endpoint for part in ("@", "?", "#")):
                problems.append("endpoint_disclosure carries userinfo/query/fragment — credentials in URLs are forbidden")

    stop_policy = config.get("stop_policy")
    if stop_policy not in STOP_POLICIES:
        problems.append(f"stop_policy must be pinned from closed vocabulary {sorted(STOP_POLICIES)} — undeclared stop policy is measurement theater")
    iteration_bound = config.get("iteration_bound")
    if not isinstance(iteration_bound, int) or isinstance(iteration_bound, bool) or iteration_bound < 1 or iteration_bound > 3:
        problems.append("iteration_bound must be a positive integer within the loop's fixed bound (1-3)")

    registration_status = config.get("registration_status")
    if registration_status not in ("template_not_executable", "exact_identity_pinned", "approved_for_execution"):
        problems.append("registration_status must be pinned template_not_executable, exact_identity_pinned, or approved_for_execution — execution readiness is machine-readable, never prose")

    cost = config.get("cost_controls")
    if not isinstance(cost, dict):
        problems.append("cost_controls block missing — unpriced measurement is never pre-registrable")
    else:
        for field in ("max_attempts", "max_iterations_per_case", "max_total_cases"):
            value = cost.get(field)
            if not isinstance(value, int) or isinstance(value, bool) or value < 1:
                problems.append(f"cost_controls.{field} must be a positive integer")
        if isinstance(cost.get("max_iterations_per_case"), int) and not isinstance(cost.get("max_iterations_per_case"), bool) and cost["max_iterations_per_case"] > 3:
            problems.append("cost_controls.max_iterations_per_case exceeds the loop's fixed bound of 3")
        if cost.get("requires_explicit_user_approval") is not True:
            problems.append("cost_controls must pin requires_explicit_user_approval true — live network/cost use is never implicit")
        # stop policy and iteration semantics must agree — a single_step
        # registration declaring multi-iteration caps is config theater
        per_case = cost.get("max_iterations_per_case")
        if stop_policy == "single_step" and isinstance(per_case, int) and per_case != 1:
            problems.append("single_step stop policy requires max_iterations_per_case exactly 1 — larger caps declare unimplemented iteration")
        if stop_policy == "fixed_bound" and isinstance(iteration_bound, int) and isinstance(per_case, int) and per_case > iteration_bound:
            problems.append("max_iterations_per_case cannot exceed the pinned iteration_bound")
        ceiling = cost.get("estimated_cost_ceiling_usd")
        if not isinstance(ceiling, (int, float)) or isinstance(ceiling, bool) or ceiling <= 0:
            problems.append("estimated_cost_ceiling_usd must be a positive number — an unpriced measurement is never pre-registrable; attempt caps alone do not price a run")

    go_no_go = config.get("go_no_go_prerequisites")
    if not isinstance(go_no_go, list) or not go_no_go:
        problems.append("go_no_go_prerequisites must be a non-empty list — the conditions under which execution is permissible must be pinned")
    elif not all(isinstance(p, str) and p.strip() for p in go_no_go):
        problems.append("go_no_go_prerequisites entries must be non-empty strings")

    digests = config.get("input_digests")

    def _pin_ok(value: object) -> bool:
        return isinstance(value, str) and len(value) == 64 and value == value.lower() and all(c in "0123456789abcdef" for c in value)

    if not isinstance(digests, dict) or not digests.get("benchmark_fixture"):
        problems.append("input_digests.benchmark_fixture pin missing")
    elif not _pin_ok(digests["benchmark_fixture"]):
        problems.append("input_digests.benchmark_fixture must be a lowercase 64-hex sha256")
    for control in ("rows", "control_fixture"):
        if not isinstance(digests, dict) or not _pin_ok(digests.get(control)):
            problems.append(f"input_digests.{control} pin missing or malformed — deterministic fixture controls separating backend variability from harness behavior must be digest-pinned; unpinned controls mean execution is not permitted")

    if config.get("malformed_backend_classification") != "separate_from_semantic_outcomes":
        problems.append("malformed-output/backend-failure classification must be pinned separate_from_semantic_outcomes — conflation is structural failure")

    if config.get("redaction_rules") != list(REDACTION_RULES):
        problems.append("redaction_rules must pin the exact standard rules verbatim — weakened redaction is structural failure")

    if config.get("honesty_boundary") != HONESTY_BOUNDARY:
        problems.append("honesty_boundary must be the exact pinned text")

    negative = config.get("negative_results_policy")
    if not isinstance(negative, dict):
        problems.append("negative_results_policy block missing")
    else:
        if negative.get("publish_regardless_of_outcome") is not True:
            problems.append("negative results must be pinned publish_regardless_of_outcome true — hiding unfavorable measurement is forbidden")
        meaning = negative.get("meaning")
        if not isinstance(meaning, str) or "not" not in meaning:
            problems.append("negative_results_policy.meaning must state what negative results do and do not establish")

    # Execution readiness is three-staged and fail-closed:
    #   template_not_executable — placeholders allowed, never runs;
    #   exact_identity_pinned — exact identity and real digest pins, structurally
    #     executable but NOT approved: user approval is external evidence,
    #     never self-asserted by this artifact;
    #   approved_for_execution — additionally requires an approval_artifact_ref
    #     pointing at externally recorded approval evidence.
    # No stage ever means the output is evidence, approval of content, or correctness.
    if registration_status in ("exact_identity_pinned", "approved_for_execution") and isinstance(backend, dict):
        for field in ("provider", "model"):
            value = backend.get(field)
            if isinstance(value, str) and "to-be-pinned" in value:
                problems.append(f"{registration_status} registration cannot carry placeholder {field} — exact identity required")
    if registration_status == "template_not_executable":
        if config.get("execution_permitted") is not False:
            problems.append("template_not_executable registrations must pin execution_permitted false")
    else:
        # zero digests are placeholders, not pins — a registration claiming
        # structural executability cannot carry them
        if isinstance(digests, dict):
            for field in ("benchmark_fixture", "rows", "control_fixture"):
                if digests.get(field) == "0" * 64:
                    problems.append(f"input_digests.{field} is the zero placeholder — not a pin; {registration_status} registrations must bind real input digests")


    # created_at honesty: evidence metadata never carries a future timestamp.
    # Templates may use a date-only value; executable registrations must use
    # a real UTC instant that is not in the future at validation time.
    created_at = config.get("created_at")
    if not isinstance(created_at, str) or not created_at.strip():
        problems.append("created_at missing — evidence metadata must be honest about when the registration was created")
    else:
        from datetime import datetime, timezone

        parsed = None
        date_only = False
        try:
            if created_at.endswith("Z"):
                parsed = datetime.fromisoformat(created_at[:-1] + "+00:00")
            elif len(created_at) == 10:
                datetime.fromisoformat(created_at)
                date_only = True
        except ValueError:
            problems.append("created_at is not a valid ISO date or instant")
        if parsed is not None:
            if parsed > datetime.now(timezone.utc):
                problems.append("created_at is in the future — evidence metadata never carries impossible timestamps")
        elif not date_only:
            problems.append("created_at must be a full UTC instant or ISO date-only — arbitrary strings are not evidence metadata")
        elif registration_status in ("exact_identity_pinned", "approved_for_execution"):
            problems.append("executable registrations must carry a full UTC instant created_at, not date-only")

    # execution_permitted exact stage correspondence — a boolean claiming
    # permission outside its stage is provenance falsification
    expected_permission = registration_status == "approved_for_execution"
    if config.get("execution_permitted") is not expected_permission:
        problems.append(
            f"execution_permitted must be exactly {expected_permission} for stage {registration_status} — "
            "template and exact_identity_pinned stages are never permission, and approved stage must assert it"
        )

    # approval reference is a digest-bound object — self-assertion or bare
    # strings are not external evidence
    approval_ref = config.get("approval_artifact_ref")
    if registration_status == "approved_for_execution":
        if not isinstance(approval_ref, dict):
            problems.append("approval_artifact_ref must be a digest-bound object {path, sha256} — external evidence is never a bare string")
        else:
            if not isinstance(approval_ref.get("path"), str) or not approval_ref["path"].strip() or approval_ref["path"] == "self":
                problems.append("approval_artifact_ref.path must reference an external artifact — never self")
            ap_sha = approval_ref.get("sha256")
            if not (isinstance(ap_sha, str) and len(ap_sha) == 64 and all(c in "0123456789abcdef" for c in ap_sha)):
                problems.append("approval_artifact_ref.sha256 must be a lowercase 64-hex digest binding the approval artifact bytes")
    elif approval_ref is not None:
        problems.append("approval_artifact_ref is meaningless outside approved_for_execution — stage semantics are fail-closed")

    # output provenance is an invariant, not builder prose — exact controlled
    # vocabulary validated fail-closed
    prov = config.get("output_provenance")
    if not isinstance(prov, dict):
        problems.append("output_provenance block missing — output provenance shape must be pinned before any live run")
    else:
        expectations = {
            "raw_response_retention": "none — raw backend responses are never persisted in artifacts, logs, or reports",
            "timestamp": "UTC instant per attempt",
        }
        for key, exact in expectations.items():
            if prov.get(key) != exact:
                problems.append(f"output_provenance.{key} must pin the exact controlled text — weakened retention/timestamp provenance is structural failure")
        draft = prov.get("draft_bytes_recorded_as", "")
        if not (isinstance(draft, str) and "sha256" in draft and "untrusted" in draft and "never raw text" in draft):
            problems.append("output_provenance.draft_bytes_recorded_as must pin digest-only untrusted draft recording — never raw text")
        resp = prov.get("backend_response_recorded_as", "")
        if not (isinstance(resp, str) and "digest" in resp and "classification" in resp and "never stored" in resp):
            problems.append("output_provenance.backend_response_recorded_as must pin digest+classification recording with raw responses never stored")
        for key in ("model_provider_identity", "input_digest_binding", "cost_metadata"):
            if not isinstance(prov.get(key), str) or not prov[key].strip():
                problems.append(f"output_provenance.{key} must be pinned non-empty")

    # cost enforcement honesty: hard caps require worst-case bounding, or the
    # vocabulary must be honest budget limiting — never enforcement theater
    enf = config.get("cost_enforcement")
    if not isinstance(enf, dict):
        problems.append("cost_enforcement block missing — cost semantics must be pinned")
    else:
        if enf.get("ceiling_is") != "hard cap — execution halts when estimated cumulative cost reaches the ceiling":
            problems.append("cost_enforcement.ceiling_is must pin the exact controlled text")
        if enf.get("enforcement_owner") != "the measurement driver process — it must check cumulative cost before every attempt and stop before exceeding; no enforcement happens inside CI because execution never happens inside CI":
            problems.append("cost_enforcement.enforcement_owner must pin the exact controlled text")
        # worst-case bounding is what makes the hard cap real: per-attempt
        # token cap and conservative per-attempt cost upper bound must be
        # pinned, so the driver can verify worst-case cumulative cost before
        # every attempt — otherwise 'stop before exceeding' is impossible
        tokens = enf.get("max_tokens_per_attempt")
        if not isinstance(tokens, int) or isinstance(tokens, bool) or tokens < 1:
            problems.append("cost_enforcement.max_tokens_per_attempt must be a positive integer — the driver cannot bound worst-case cost without a per-attempt token cap")
        upper = enf.get("conservative_cost_upper_bound_per_attempt_usd")
        if not isinstance(upper, (int, float)) or isinstance(upper, bool) or upper <= 0:
            problems.append("cost_enforcement.conservative_cost_upper_bound_per_attempt_usd must be a positive number — pre-attempt worst-case verification requires a conservative per-attempt bound")
        if enf.get("driver_rule") != "before every attempt, verify cumulative_cost + conservative_cost_upper_bound_per_attempt_usd <= estimated_cost_ceiling_usd; abort the run otherwise":
            problems.append("cost_enforcement.driver_rule must pin the exact pre-attempt worst-case verification rule")

    if config.get("ci_execution") is not False:
        problems.append("ci_execution must be pinned false — live network execution in CI is forbidden")
    return problems


def build_live_preregistration(
    *,
    provider: str,
    model: str,
    benchmark_fixture_sha256: str,
    rows_sha256: str,
    control_fixture_sha256: str,
    go_no_go_prerequisites: list[str],
    stop_policy: str = "single_step",
    iteration_bound: int = 1,
    registration_status: str = "template_not_executable",
    approval_artifact_ref: str | None = None,
    max_attempts: int = 1,
    max_iterations_per_case: int = 1,
    max_total_cases: int = 10,
    max_tokens_per_attempt: int = 4096,
    conservative_cost_upper_bound_per_attempt_usd: float = 0.05,
    endpoint_disclosure: str | None = None,
    estimated_cost_ceiling_usd: float | None = None,
    created_at: str,
) -> dict:
    backend: dict = {"kind": "llm", "provider": provider, "model": model, "network_used": True}
    if endpoint_disclosure is not None:
        backend["endpoint_disclosure"] = endpoint_disclosure
    return {
        "schema": SCHEMA,
        "created_at": created_at,
        "backend": backend,
        "cost_controls": {
            "max_attempts": max_attempts,
            "max_iterations_per_case": max_iterations_per_case,
            "max_total_cases": max_total_cases,
            "estimated_cost_ceiling_usd": estimated_cost_ceiling_usd,
            "requires_explicit_user_approval": True,
        },
        "go_no_go_prerequisites": go_no_go_prerequisites,
        "stop_policy": stop_policy,
        "iteration_bound": iteration_bound,
        "registration_status": registration_status,
        "execution_permitted": registration_status == "approved_for_execution",
        "approval_artifact_ref": approval_artifact_ref,
        "input_digests": {
            "benchmark_fixture": benchmark_fixture_sha256,
            "rows": rows_sha256,
            "control_fixture": control_fixture_sha256,
        },
        "malformed_backend_classification": "separate_from_semantic_outcomes",
        "redaction_rules": list(REDACTION_RULES),
        "honesty_boundary": HONESTY_BOUNDARY,
        "negative_results_policy": {
            "publish_regardless_of_outcome": True,
            "meaning": (
                "negative results — zero discriminatory routing, backend failures dominating, "
                "malformed output dominating — are measurement outcomes about the production path, "
                "not defects in the measurement; they are published at full prominence and do not "
                "establish that replacement iteration does or does not work"
            ),
        },
        "ci_execution": False,
        "output_provenance": {
            "draft_bytes_recorded_as": "sha256 digest of exact untrusted draft bytes — never raw text in the report",
            "backend_response_recorded_as": "digest plus classification (validated/malformed_or_schema_invalid_output/backend_failure) — raw responses are never stored",
            "model_provider_identity": "copied verbatim from this registration's backend disclosure",
            "input_digest_binding": "measurement rows and outputs carry the same digest pins as this registration — mismatched inputs invalidate the run",
            "timestamp": "UTC instant per attempt",
            "cost_metadata": "attempt count and per-call token usage when disclosed by the backend, recorded numerically — never estimated silently",
            "raw_response_retention": "none — raw backend responses are never persisted in artifacts, logs, or reports",
        },
        "cost_enforcement": {
            "ceiling_is": "hard cap — execution halts when estimated cumulative cost reaches the ceiling",
            "enforcement_owner": "the measurement driver process — it must check cumulative cost before every attempt and stop before exceeding; no enforcement happens inside CI because execution never happens inside CI",
            "max_tokens_per_attempt": max_tokens_per_attempt,
            "conservative_cost_upper_bound_per_attempt_usd": conservative_cost_upper_bound_per_attempt_usd,
            "driver_rule": "before every attempt, verify cumulative_cost + conservative_cost_upper_bound_per_attempt_usd <= estimated_cost_ceiling_usd; abort the run otherwise",
        },
    }

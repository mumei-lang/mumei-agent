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
STOP_POLICIES = frozenset({"fixed_bound"})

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
        if cost.get("estimated_cost_ceiling_usd") is not None:
            ceiling = cost["estimated_cost_ceiling_usd"]
            if not isinstance(ceiling, (int, float)) or isinstance(ceiling, bool) or ceiling <= 0:
                problems.append("estimated_cost_ceiling_usd must be a positive number when declared")
        if cost.get("requires_explicit_user_approval") is not True:
            problems.append("cost_controls must pin requires_explicit_user_approval true — live network/cost use is never implicit")

    go_no_go = config.get("go_no_go_prerequisites")
    if not isinstance(go_no_go, list) or not go_no_go:
        problems.append("go_no_go_prerequisites must be a non-empty list — the conditions under which execution is permissible must be pinned")
    elif not all(isinstance(p, str) and p.strip() for p in go_no_go):
        problems.append("go_no_go_prerequisites entries must be non-empty strings")

    digests = config.get("input_digests")
    if not isinstance(digests, dict) or not digests.get("benchmark_fixture"):
        problems.append("input_digests.benchmark_fixture pin missing")
    elif not (isinstance(digests["benchmark_fixture"], str) and len(digests["benchmark_fixture"]) == 64 and all(c in "0123456789abcdef" for c in digests["benchmark_fixture"])):
        problems.append("input_digests.benchmark_fixture must be a lowercase 64-hex sha256")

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

    if config.get("ci_execution") is not False:
        problems.append("ci_execution must be pinned false — live network execution in CI is forbidden")
    return problems


def build_live_preregistration(
    *,
    provider: str,
    model: str,
    benchmark_fixture_sha256: str,
    go_no_go_prerequisites: list[str],
    max_attempts: int = 1,
    max_iterations_per_case: int = 1,
    max_total_cases: int = 10,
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
        "input_digests": {"benchmark_fixture": benchmark_fixture_sha256},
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
    }

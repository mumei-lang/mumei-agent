"""Drift and cross-repo consumer tests for the generated static option mapping."""

from __future__ import annotations

import argparse
import copy
import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path, PureWindowsPath

import pytest

from agent.proofcert import assess_evidence_generation
from scripts import generate_option_surface_mapping as generator
from scripts import validate_option_mapping as validator
from tests.evidence_generation_fixtures import evidence_generation_v1
from tests.test_verify_distribution import _argv, _fixture, _run, _write_core


@pytest.fixture(scope="module")
def documents():
    return tuple(
        validator.load_json(validator.ROOT / name)
        for name in (
            validator.TAXONOMY,
            validator.CONTRACT,
            validator.MAPPING,
            validator.ANNOTATIONS,
        )
    )


def row_for(mapping, key):
    return next(
        row
        for row in mapping["surfaces"]
        if row["canonical_id"] == "mumei_agent." + key
    )


def test_projects_live_surfaces_and_docs(monkeypatch, documents):
    taxonomy, contract, mapping, annotations = documents
    rows = generator.discover_rows()
    expected = generator.build_mapping(rows, annotations, taxonomy, contract)
    assert validator.validate_documents(taxonomy, contract, mapping, annotations) == []
    assert (validator.ROOT / validator.MAPPING).read_text() == generator.render_json(
        expected
    )
    assert (validator.ROOT / generator.HUMAN).read_text() == generator.render_human(
        expected
    )
    assert {row["surface_kind"] for row in rows} >= {
        "cli_command",
        "cli_option",
        "cli_positional",
        "environment_variable",
        "config_key",
        "mcp_tool",
        "mcp_parameter",
        "workflow_lane",
    }
    monkeypatch.setattr(generator, "discover_rows", lambda *args: copy.deepcopy(rows))
    monkeypatch.setattr(sys, "argv", ["generate_option_surface_mapping.py", "--check"])
    assert generator.main() == 0


def test_alias_and_opposite_actions_preserve_the_setting_identity(documents):
    mapping = documents[2]
    command = row_for(mapping, "cli.validate_code")
    assert command["aliases"] == ["verify-foreign"]
    row = row_for(mapping, "cli.proliferate.enable_lean_fallback")
    assert row["surface_spellings"] == [
        "--enable-lean-fallback",
        "--disable-lean-fallback",
    ]
    assert row["value_shape"]["const"] is True
    assert row["value_shape"]["alternate_actions"][0]["const"] is False


def test_validate_code_group_spellings_resolve_to_the_same_input(documents):
    mapping = documents[2]
    command = row_for(mapping, "cli.validate_code")
    (group,) = command["value_shape"]["mutually_exclusive_groups"]
    assert group["required"]
    option = row_for(mapping, "cli.validate_code.input")
    assert group["members"] == [["--input"], ["--file"]]
    assert option["surface_spellings"] == ["--input", "--file"]
    assert option["value_shape"]["alternate_actions"][0]["spellings"] == ["--file"]


def test_health_verifier_and_checkout_are_toolchain_settings(documents):
    for name in ("mumei_bin", "mumei_repo"):
        row = row_for(documents[2], f"cli.health.{name}")
        assert row["effect_facets"] == ["environment.toolchain_resolution"]
        assert row["evidence_identity_roles"] == ["operational_only"]


@pytest.mark.parametrize(
    ("launcher", "command", "suffix"),
    [
        ("mumei-heal", "heal", ".source_file"),
        ("mumei-extract-spec", "extract-spec", ".text"),
        ("mumei-agent-mcp", "mcp-server", ""),
    ],
)
def test_console_launchers_share_subcommand_surfaces(
    documents, launcher, command, suffix
):
    mapping = documents[2]
    command_key = f"cli.{command.replace('-', '_')}"
    assert launcher in row_for(mapping, command_key)["aliases"]
    old_prefix = f"mumei_agent.cli.entry.{launcher.replace('-', '_')}"
    assert not any(
        row["canonical_id"].startswith(old_prefix) for row in mapping["surfaces"]
    )
    old_id = old_prefix + suffix
    assert validator.canonical_row(mapping, old_id) == (None, "withdrawn_canonical_id")
    tombstone = next(
        entry
        for entry in mapping["canonical_id_compatibility"]["withdrawn_ids"]
        if entry["canonical_id"] == old_id
    )
    assert tombstone["replacement_canonical_id"] == row_for(
        mapping, command_key + suffix
    )["canonical_id"]


def test_console_alias_parser_drift_fails_closed(monkeypatch):
    from agent import extract_spec

    def different_launcher(args=None):
        parser = extract_spec.build_parser()
        parser.add_argument("--console-only")
        parser.parse_args()

    monkeypatch.setattr(extract_spec, "main", different_launcher)
    with pytest.raises(ValueError, match="console alias parser drift: mumei-extract-spec"):
        generator.cli_rows()


def test_generated_paths_use_forward_slashes(monkeypatch, documents):
    taxonomy, contract, mapping, annotations = documents
    for name in ("WORKFLOW", "ANNOTATIONS", "MAPPING"):
        monkeypatch.setattr(generator, name, PureWindowsPath(getattr(generator, name)))
    generated = generator.build_mapping(
        copy.deepcopy(mapping["surfaces"]), annotations, taxonomy, contract
    )
    assert generated["generation_inputs"] == mapping["generation_inputs"]
    assert f"(../{validator.MAPPING.as_posix()})" in generator.render_human(generated)


def test_mcp_launcher_argparse_drift_is_captured(monkeypatch, documents):
    from agent import mcp_server

    def new_launcher():
        parser = argparse.ArgumentParser()
        parser.add_argument("--new-launcher-option", action="store_true")
        parser.parse_args()

    monkeypatch.setattr(mcp_server, "main", new_launcher)
    rows = generator.cli_rows()
    added = [row for row in rows if row["spelling"] == "--new-launcher-option"]
    assert [row["command_path"] for row in added] == ["mcp-server"]
    assert "mumei-agent-mcp" in row_for({"surfaces": rows}, "cli.mcp_server")["aliases"]
    assert all(row["canonical_id"] not in documents[3]["annotations"] for row in added)


@pytest.mark.parametrize("surface", ["cli", "env", "mcp"], ids=["cli", "env", "mcp"])
@pytest.mark.parametrize(
    "change", ["new", "shape"], ids=["unannotated", "signature-drift"]
)
def test_real_surface_changes_require_annotation_or_regeneration(
    monkeypatch, documents, surface, change
):
    taxonomy, contract, mapping, annotations = documents
    if surface == "cli":
        from agent import cli_reference

        parser = cli_reference._parser_for_command("config")
        if change == "new":
            parser.add_argument("--new-assurance-check", action="store_true")
        else:
            parser.set_defaults(json=True)
        original = cli_reference._parser_for_command
        monkeypatch.setattr(
            cli_reference,
            "_parser_for_command",
            lambda command: parser if command == "config" else original(command),
        )
        changed = [
            row for row in generator.cli_rows() if row["command_path"] == "config"
        ]
        old = [
            row for row in mapping["surfaces"] if row.get("command_path") != "config"
        ]
    elif surface == "env":
        from agent import env_reference

        registry = list(env_reference.ENV_VARS)
        existing = next(
            idx for idx, var in enumerate(registry) if var.name == "CONTROLS_GATE"
        )
        if change == "new":
            registry.append(
                replace(
                    registry[existing], name="NEW_ASSURANCE_CHECK", config_field=None
                )
            )
        else:
            registry[existing] = replace(registry[existing], kind="toggle")
        monkeypatch.setattr(env_reference, "ENV_VARS", tuple(registry))
        changed = generator.env_config_rows()
        old = [
            row
            for row in mapping["surfaces"]
            if row["surface_kind"] not in {"environment_variable", "config_key"}
        ]
    else:
        from agent import mcp_server

        if change == "new":
            from mcp.server.mcpserver import MCPServer

            server = MCPServer("surface-drift-fixture")

            @server.tool()
            def new_assurance_check(check: bool = False) -> str:
                return "enabled" if check else "disabled"

            monkeypatch.setattr(mcp_server, "mcp", server)
            changed = generator.mcp_rows()
            old = mapping["surfaces"]
        else:
            registered = mcp_server.mcp.list_tools

            async def changed_signature():
                tools = await registered()
                tool = next(tool for tool in tools if tool.name == "heal_file")
                schema = copy.deepcopy(tool.input_schema)
                param = next(iter(schema["properties"]))
                schema["properties"][param]["type"] = "integer"
                return [tool.model_copy(update={"input_schema": schema})]

            monkeypatch.setattr(mcp_server.mcp, "list_tools", changed_signature)
            changed = generator.mcp_rows()
            old = [
                row
                for row in mapping["surfaces"]
                if not row["canonical_id"].startswith("mumei_agent.mcp.heal_file")
            ]

    def discover(*_args):
        return [*copy.deepcopy(old), *changed]

    monkeypatch.setattr(generator, "discover_rows", discover)
    monkeypatch.setattr(sys, "argv", ["generate_option_surface_mapping.py", "--check"])
    assert generator.main() == 1
    if change == "new":
        with pytest.raises(ValueError, match="unannotated surfaces"):
            generator.build_mapping(discover(), annotations, taxonomy, contract)
    else:
        rebuilt = generator.build_mapping(discover(), annotations, taxonomy, contract)
        assert generator.render_human(rebuilt) == generator.render_human(mapping)
        assert generator.render_json(rebuilt) != generator.render_json(mapping)


@pytest.fixture
def small_mapping(documents):
    taxonomy, contract, mapping, annotations = documents
    keys = (
        "cli.verify_distribution.evidence_pin",
        "cli.verify_distribution.attempt_timeout",
        "cli.validate_code",
        "config.api_key",
        "env.LLM_API_KEY",
        "env.OPENAI_API_KEY",
        "workflow.verify_examples.verify",
    )
    rows = [copy.deepcopy(row_for(mapping, key)) for key in keys]
    ids = {row["canonical_id"] for row in rows}
    small = copy.deepcopy(mapping)
    small["surfaces"] = rows
    small["canonical_id_compatibility"]["aliases"] = [
        alias
        for alias in small["canonical_id_compatibility"]["aliases"]
        if alias["canonical_id"] in ids
    ]
    small["canonical_id_compatibility"]["withdrawn_ids"] = []
    notes = {
        **annotations,
        "annotations": {key: annotations["annotations"][key] for key in ids},
    }
    return taxonomy, contract, small, notes


@pytest.mark.parametrize(
    ("field", "value", "error"),
    [
        ("surface_kind", "future_kind", "unknown_surface_kind"),
        ("lifecycle_state", "future_state", "unknown_lifecycle_state"),
        ("stability_state", "future_state", "unknown_stability_state"),
        ("inventory_state", "future_state", "unknown_inventory_state"),
        ("provenance_kinds", ["future_provenance"], "unknown_provenance_kind"),
        ("secret_value_policy", "future_policy", "unknown_secret_value_policy"),
        ("evidence_identity_roles", ["future_role"], "unknown_evidence_identity_role"),
        ("effect_facets", ["unknown.facet"], "unknown_effect_facet"),
        ("capabilities", ["future_capability"], "unknown_capability_id"),
        ("spelling", [], "malformed_mapping:surface_mapping:surfaces.0.spelling"),
        (
            "effect_facets",
            ["operational.general"],
            "unmapped_evidence_affecting_surface",
        ),
        (
            "evidence_identity_roles",
            ["operational_only"],
            "unmapped_evidence_affecting_surface",
        ),
        (
            "effect_facets",
            [],
            "malformed_mapping:surface_mapping:surfaces.0.effect_facets",
        ),
    ],
    ids=[
        "kind",
        "lifecycle",
        "stability",
        "inventory",
        "provenance",
        "secret",
        "role",
        "facet",
        "capability",
        "type",
        "unmapped-role",
        "downgraded-role",
        "empty-facets",
    ],
)
def test_unknown_vocabulary_and_malformed_rows_fail_closed(
    small_mapping, field, value, error
):
    taxonomy, contract, mapping, annotations = small_mapping
    mapping["surfaces"][0][field] = value
    assert error in validator.validate_documents(
        taxonomy, contract, mapping, annotations
    )


@pytest.mark.parametrize(
    ("document", "field", "value", "error"),
    [
        (
            0,
            "schema_version",
            "mumei.option-taxonomy/v2",
            "unsupported_schema_version:taxonomy",
        ),
        (
            1,
            "schema_version",
            "mumei.capability-contract/v2",
            "unsupported_schema_version:capability_contract",
        ),
        (
            2,
            "schema_version",
            "mumei.option-surface-mapping/v2",
            "unsupported_schema_version:surface_mapping",
        ),
        (
            3,
            "schema_version",
            "mumei.option-surface-annotations/v2",
            "unsupported_schema_version:annotations",
        ),
        (0, "taxonomy_revision", "future", "unsupported_taxonomy_revision"),
        (1, "contract_revision", "future", "unsupported_capability_contract_revision"),
    ],
    ids=[
        "taxonomy-v2",
        "contract-v2",
        "mapping-v2",
        "annotation-v2",
        "taxonomy-rev",
        "contract-rev",
    ],
)
def test_unsupported_contract_versions(small_mapping, document, field, value, error):
    documents = list(small_mapping)
    documents[document] = {**documents[document], field: value}
    assert error in validator.validate_documents(*documents)


def test_excluded_and_unknown_applicability_are_not_evidence(small_mapping):
    taxonomy, contract, mapping, annotations = small_mapping
    row = mapping["surfaces"][0]
    canonical_id = row["canonical_id"]
    row["applicability"]["state"] = "unknown"
    assert "unmapped_evidence_affecting_surface" in validator.validate_documents(
        taxonomy, contract, mapping, annotations
    )
    row["inventory_state"] = row["lifecycle_state"] = "deferred"
    row["exclusion_reason"] = " "
    assert (
        "malformed_mapping:excluded_surface_without_reason"
        in validator.validate_documents(taxonomy, contract, mapping, annotations)
    )
    assert validator.canonical_row(mapping, canonical_id) == (
        None,
        "unavailable_canonical_id",
    )


def test_unknown_duplicate_and_withdrawn_canonical_ids(small_mapping):
    taxonomy, contract, mapping, annotations = small_mapping
    row = mapping["surfaces"][0]
    canonical_id = row["canonical_id"]
    assert validator.canonical_row(mapping, canonical_id) == (row, None)
    assert validator.canonical_row(mapping, "mumei_agent.future") == (
        None,
        "unknown_canonical_id",
    )
    mapping["surfaces"].append(copy.deepcopy(row))
    errors = validator.validate_documents(taxonomy, contract, mapping, annotations)
    assert "malformed_mapping:surface_mapping:duplicate_canonical_id" in errors
    assert "malformed_mapping:surface_mapping:duplicate_surface_id" in errors
    mapping["surfaces"].pop()
    compatibility = mapping["canonical_id_compatibility"]
    compatibility["withdrawn_ids"].append(
        {"canonical_id": canonical_id, "reason": "retired fixture"}
    )
    assert validator.canonical_row(mapping, canonical_id) == (
        None,
        "withdrawn_canonical_id",
    )
    errors = validator.validate_documents(taxonomy, contract, mapping, annotations)
    assert "malformed_mapping:compatibility:withdrawn_id_still_inventoried" in errors
    row["applicability"]["applicable_surface_refs"] = ["mumei_agent.future"]
    assert (
        "unknown_canonical_id:applicability_surface_ref"
        in validator.validate_documents(taxonomy, contract, mapping, annotations)
    )


def test_deprecation_keeps_canonical_identity_interpretable(small_mapping):
    taxonomy, contract, mapping, annotations = small_mapping
    row = mapping["surfaces"][0]
    canonical_id = row["canonical_id"]
    row["lifecycle_state"] = row["inventory_state"] = "deprecated"
    row["exclusion_reason"] = "Deprecated but still interpreted."
    mapping["canonical_id_compatibility"]["deprecated_ids"] = [
        {"canonical_id": canonical_id, "reason": row["exclusion_reason"]}
    ]
    assert validator.validate_documents(taxonomy, contract, mapping, annotations) == []
    assert validator.canonical_row(mapping, canonical_id) == (row, None)


def test_validator_rejects_malformed_json_without_echoing_values(tmp_path):
    path = tmp_path / "mapping.json"
    path.write_text('{"same_id": "fixture", "same_id": "duplicate"}')
    with pytest.raises(ValueError, match="^malformed JSON: mapping.json$"):
        validator.load_json(path)


def test_regeneration_requires_persistent_withdrawal_tombstones(small_mapping):
    _, _, previous, _ = small_mapping
    current = copy.deepcopy(previous)
    generator.require_canonical_history(previous, current)
    canonical_id = current["surfaces"].pop(0)["canonical_id"]
    with pytest.raises(ValueError, match="require withdrawal tombstones"):
        generator.require_canonical_history(previous, current)
    current["canonical_id_compatibility"]["withdrawn_ids"] = [
        {"canonical_id": canonical_id, "reason": "Retired fixture"}
    ]
    generator.require_canonical_history(previous, current)

    future = copy.deepcopy(current)
    future["canonical_id_compatibility"]["withdrawn_ids"].clear()
    with pytest.raises(ValueError, match="require withdrawal tombstones"):
        generator.require_canonical_history(current, future)


def test_workflow_lane_identity_is_not_command_spelling(tmp_path, small_mapping):
    taxonomy, contract, mapping, annotations = small_mapping
    workflow = tmp_path / "workflow.yml"
    template = "\n".join(
        ("jobs:", "  verify:", "    steps:", "      - id: verify", "        run: {}")
    )
    original = row_for(mapping, "workflow.verify_examples.verify")
    fingerprints = set()
    for invocation in (
        "python scripts/ci_verify.py examples/*.mm",
        "verify_examples --input examples/",
    ):
        workflow.write_text(template.format(invocation))
        lane = generator.workflow_rows(workflow)[0]
        assert lane["canonical_id"] == original["canonical_id"]
        assert lane["value_shape"]["execution_lane_instance_id"] == "verify-main"
        fingerprints.add(lane["value_shape"]["step_body_sha256"])
        assert invocation not in json.dumps(lane)
    assert len(fingerprints) == 2
    assert original["capabilities"] == ["verify_contract"]
    original["value_shape"]["execution_lane_instance_id"] = "verify_examples --input"
    assert "unknown_execution_lane_instance_id" in validator.validate_documents(
        taxonomy, contract, mapping, annotations
    )
    workflow.write_text(
        template.replace("id: verify", "id: renamed").format("verify_examples")
    )
    with pytest.raises(ValueError, match="binding target"):
        generator.workflow_rows(workflow)


def test_preset_expansions_are_static_and_reference_known_env_fields(documents):
    mapping = documents[2]
    preset = row_for(mapping, "env.MUMEI_AGENT_PRESET")
    assert "mumei_agent.env.CONTROLS_GATE" in preset["profile_expansions"]["ci-strict"]
    assert (
        "profile_expansion" in row_for(mapping, "env.CONTROLS_GATE")["provenance_kinds"]
    )
    profile = row_for(mapping, "env.MUMEI_LLM_PROFILE")
    assert profile["profile_expansions"]["local-small"] == [
        "mumei_agent.env.LLM_MAX_TOKENS",
        "mumei_agent.env.LLM_MODEL",
    ]
    assert (
        profile["value_shape"]["preset_values"]["local-small"]["LLM_MAX_TOKENS"] == 2048
    )
    assert validator.canonical_row(mapping, profile["canonical_id"]) == (
        None,
        "unavailable_canonical_id",
    )


@pytest.mark.parametrize(
    ("exact", "core_exit"),
    [(True, 0), (True, 2), (False, 0)],
    ids=["exact-recheck-accepts", "exact-recheck-denies", "legacy-unknown"],
)
def test_cross_repo_certificate_policy_fixture(
    tmp_path, capsys, documents, exact, core_exit
):
    _, contract, mapping, _ = documents
    core, bundle, source = _fixture(tmp_path, runtime=False)
    if core_exit:
        _write_core(tmp_path, cert_exit=core_exit)
    certificate_path = bundle / "proof-cert.json"
    producer = json.loads(certificate_path.read_text())
    atom = producer["atoms"][0]
    producer["declared_policy"] = {
        "policy_accepted": True,
        "fresh": True,
        "trust_admitted": True,
        "independent": True,
        "suppress_recheck": True,
    }
    if exact:
        atom["encoding"] = "bv64"
        atom["evidence_generation"] = evidence_generation_v1(
            integer_encoding="bv64",
            f64_model="ieee754",
            fixed_width_overflow_check=True,
            vacuity_check=True,
        )
    else:
        atom.pop("evidence_generation")
    certificate_path.write_text(json.dumps(producer))

    static_timeout = row_for(mapping, "cli.verify_distribution.attempt_timeout")
    static_pin = row_for(mapping, "cli.verify_distribution.evidence_pin")
    workflow_lane = row_for(mapping, "workflow.verify_examples.verify")
    assert static_timeout["effect_facets"] == ["solver_resource.external_tool_timeout"]
    assert static_pin["effect_facets"] == ["consumer_policy.evidence_pin"]
    assert any(
        lane["execution_lane_instance_id"]
        == workflow_lane["value_shape"]["execution_lane_instance_id"]
        and lane["capability_id"] == "verify_contract"
        for lane in contract["lane_bindings"]
    )

    consumer_pin = tmp_path / "consumer-pin.json"
    consumer_pin.write_text(
        json.dumps({"schema": "mumei.evidence-pin/v1", "defaults": {}})
    )
    adoption_guidance = {"posture": "report-first", "audience": "human reviewer"}
    code, out, err = _run(
        capsys, _argv(core, bundle, source, "--evidence-pin", str(consumer_pin))
    )
    assert err == ""
    report = json.loads(out)
    role = report["roles"]["proof_certificate"]
    assert report["roles"]["runtime_observation"]["status"] == "skipped"
    assert "declared_policy" not in out and adoption_guidance["posture"] not in out
    assessment = assess_evidence_generation(producer)
    if exact:
        assert assessment["state"] == "exact_v1"
        facts = atom["evidence_generation"]
        assert facts["semantic_model"] == {
            "integer_encoding": "bv64",
            "f64_model": "ieee754",
        }
        assert facts["additional_checks"]["fixed_width_overflow_check"]
        assert facts["assurance_checks"]["vacuity_check"]
        assert facts["execution_envelope"]["status"] == "deferred"
        if core_exit:
            assert code == 1 and role["status"] == "inconclusive"
            assert role["reason"] == "unclaimed_exit_outcome"
        else:
            assert code == 0 and role["status"] == "accepted"
        assert role["report"]["sequence"]["timeout_ms"] == 60_000
        assert "producer_authenticity" in role["checks_not_performed"]
        assert str(consumer_pin) in Path(str(core) + ".cert-args").read_text()
    else:
        assert assessment["state"] == "unknown_generation"
        assert code == 1 and role["status"] == "unsupported"
        assert role["reason"] == "unknown_generation_evidence"
        assert role["checks_not_performed"] == ["proof_certificate_independent_recheck"]
        assert not Path(str(core) + ".cert-args").exists()


def test_static_and_runtime_outputs_never_export_secret_values(monkeypatch, documents):
    mapping = documents[2]
    sentinel = "FAKE_" + "SECRET_SENTINEL_DO_NOT_LEAK"
    credentials = dict.fromkeys(
        ("LLM_API_KEY", "OPENAI_API_KEY", "GITHUB_TOKEN", "LATENT_PROTOCOL_KEY"),
        sentinel,
    )
    for name in credentials:
        monkeypatch.setenv(name, sentinel)
        row = row_for(mapping, f"env.{name}")
        assert row["env_registry"]["sensitive"]
        assert row["secret_value_policy"] in {"redacted", "presence_only"}
    base_url = f"https://user:{sentinel}@example.test/v1?key={sentinel}"
    monkeypatch.setenv("LLM_BASE_URL", base_url)
    captured = subprocess.run(
        [sys.executable, "-m", "agent", "config", "--json", "--all"],
        cwd=validator.ROOT,
        capture_output=True,
        text=True,
        check=True,
        env={
            **credentials,
            "LLM_BASE_URL": base_url,
            "PYTHON_DOTENV_DISABLED": "1",
            "MUMEI_AGENT_PRESET": "ci-strict",
            "MUMEI_LLM_PROFILE": "local-small",
            "LLM_MODEL": "test-model",
        },
    )
    if sentinel in captured.stdout or sentinel in captured.stderr:
        pytest.fail("Runtime config output contained the secret sentinel", pytrace=False)
    settings = {entry["name"]: entry for entry in json.loads(captured.stdout)["env"]}
    assert settings["LLM_MODEL"]["source"] == "env"
    assert settings["LLM_MODEL"]["effective"] == "test-model"
    assert settings["LLM_MAX_TOKENS"]["source"] == "llm-profile"
    assert settings["LLM_MAX_TOKENS"]["effective"] == 2048
    assert settings["CONTROLS_GATE"]["source"] == "preset"
    assert settings["CONTROLS_GATE"]["effective"] == "require"
    assert settings["LLM_MAX_RETRIES"]["source"] == "default"
    assert settings["LLM_API_KEY"]["set"]
    assert (
        "value" not in settings["LLM_API_KEY"]
        and "effective" not in settings["LLM_API_KEY"]
    )
    assert settings["LLM_BASE_URL"]["effective"] == "https://example.test/v1"

    taxonomy, contract, _, annotations = documents
    generated = generator.build_mapping(
        generator.discover_rows(), annotations, taxonomy, contract
    )
    for rendered in (generator.render_json(generated), generator.render_human(generated)):
        if sentinel in rendered:
            pytest.fail("Static option projection contained the secret sentinel", pytrace=False)

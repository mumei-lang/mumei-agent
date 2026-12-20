#!/usr/bin/env python3
"""Generate the agent static surface mapping from declarations, never live settings."""

from __future__ import annotations

import argparse
import asyncio
import json
import subprocess
import sys
import tomllib
from collections.abc import Callable
from hashlib import sha256
from importlib import import_module
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.validate_option_mapping import (
    ANNOTATIONS,
    CONTRACT,
    MAPPING,
    TAXONOMY,
    load_json,
    validate_annotations,
    validate_documents,
)

HUMAN = Path("docs/OPTION_SURFACE_MAPPING.md")
WORKFLOW = Path(".github/workflows/verify-examples.yml")
NAMESPACE = "mumei_agent"
CONSOLE_ALIASES = {
    "mumei-agent-mcp": ("mcp-server", "agent.mcp_server:main"),
    "mumei-extract-spec": ("extract-spec", "agent.extract_spec:main"),
    "mumei-heal": ("heal", "agent.self_healing:main"),
}
MERGED_CONSOLE_IDS = (
    "mumei_agent_mcp",
    "mumei_extract_spec",
    "mumei_extract_spec.check_contradiction_only",
    "mumei_extract_spec.code_file",
    "mumei_extract_spec.code_language",
    "mumei_extract_spec.domain",
    "mumei_extract_spec.forge",
    "mumei_extract_spec.forge_dry_run",
    "mumei_extract_spec.forge_log_path",
    "mumei_extract_spec.forge_tasks_dir",
    "mumei_extract_spec.from_tests",
    "mumei_extract_spec.from_tests_language",
    "mumei_extract_spec.generate",
    "mumei_extract_spec.generate_output",
    "mumei_extract_spec.help",
    "mumei_extract_spec.max_generation_retries",
    "mumei_extract_spec.max_refinements",
    "mumei_extract_spec.max_retries",
    "mumei_extract_spec.mumei_repo",
    "mumei_extract_spec.observations_output",
    "mumei_extract_spec.output",
    "mumei_extract_spec.requirements_file",
    "mumei_extract_spec.text",
    "mumei_extract_spec.text_file",
    "mumei_extract_spec.traceability_output",
    "mumei_heal",
    "mumei_heal.allow_contract_erosion",
    "mumei_heal.budget_policy",
    "mumei_heal.charter_lock",
    "mumei_heal.controls_gate",
    "mumei_heal.generate",
    "mumei_heal.help",
    "mumei_heal.max_retries",
    "mumei_heal.output",
    "mumei_heal.proof_cert_out",
    "mumei_heal.source_file",
    "mumei_heal.strategy",
)
WITHDRAWN_IDS = tuple(
    {
        "canonical_id": f"{NAMESPACE}.cli.entry.{key}",
        "reason": "Standalone launcher shares the subcommand's canonical surface.",
        "replacement_canonical_id": f"{NAMESPACE}.cli.{command}{key[len(name):]}",
    }
    for key in MERGED_CONSOLE_IDS
    for name in (key.partition(".")[0],)
    for command in (CONSOLE_ALIASES[name.replace("_", "-")][0].replace("-", "_"),)
)


def surface(
    kind: str,
    key: str,
    spelling: str,
    source: tuple[str, str],
    *,
    aliases: tuple[str, ...] = (),
    provenance: tuple[str, ...] = (),
    **metadata: object,
) -> dict:
    return {
        "surface_id": f"{kind}:{key}",
        "canonical_id": f"{NAMESPACE}.{key}",
        "surface_kind": kind,
        "spelling": spelling,
        "surface_spellings": [spelling, *aliases],
        "aliases": list(aliases),
        "lifecycle_state": "active",
        "stability_state": "stable",
        "inventory_state": "inventoried",
        "capabilities": [],
        "applicability": {
            "state": "conditionally_applicable",
            "condition": "Static declaration only; runtime application is not established.",
            "applicable_capabilities": [],
            "not_applicable_capabilities": [],
        },
        "provenance_kinds": list(provenance),
        "secret_value_policy": "not_sensitive",
        "source": {"kind": source[0], "detail": source[1]},
        **metadata,
    }


def parser_rows(
    parser: argparse.ArgumentParser,
    key: str,
    command: str,
    spellings: tuple[str, ...],
    source: str,
) -> list[dict]:
    origin = ("argparse_capture", source)
    rows = [
        surface(
            "cli_command",
            key,
            spellings[0],
            origin,
            aliases=spellings[1:],
            provenance=("explicit_cli",),
            command_path=command,
            value_shape={
                "allow_abbrev": parser.allow_abbrev,
                "mutually_exclusive_groups": [
                    {
                        "required": group.required,
                        "members": [
                            action.option_strings or [action.dest]
                            for action in group._group_actions
                        ],
                    }
                    for group in parser._mutually_exclusive_groups
                    if any(
                        action.help != argparse.SUPPRESS
                        for action in group._group_actions
                    )
                ],
            },
        )
    ]
    options: dict[str, dict] = {}
    visible_options = {
        action.dest
        for action in parser._actions
        if action.option_strings and action.help != argparse.SUPPRESS
    }
    for action in parser._actions:
        if action.help == argparse.SUPPRESS and not (
            action.option_strings and action.dest in visible_options
        ):
            continue
        if isinstance(action, argparse._SubParsersAction):
            children: dict[argparse.ArgumentParser, list[str]] = {}
            for name, child in action.choices.items():
                children.setdefault(child, []).append(name)
            for child, names in children.items():
                name = names[0]
                rows.extend(
                    parser_rows(
                        child,
                        f"{key}.{name.replace('-', '_')}",
                        f"{command} {name}",
                        tuple(
                            f"{spelling} {alias}"
                            for alias in names
                            for spelling in spellings
                        ),
                        source,
                    )
                )
            rows[0]["value_shape"]["subcommand_required"] = action.required
            continue
        leaf = action.dest.replace("-", "_")
        names = sorted(
            action.option_strings, key=lambda name: not name.startswith("--")
        )
        choices = action.choices
        if isinstance(choices, (set, frozenset)):
            choices = sorted(choices)
        converter = action.type
        # Positional required is an argparse implementation detail that
        # differs for nargs="*" between Python 3.11 and later versions.
        required = action.required if names else action.nargs not in {
            0, argparse.OPTIONAL, argparse.ZERO_OR_MORE, argparse.REMAINDER,
        }
        value_shape = {
            "destination": action.dest,
            "action": type(action).__name__,
            "required": required,
            "nargs": action.nargs,
            "metavar": action.metavar,
            "default": action.default,
            "choices": None if choices is None else list(choices),
            "type": None if converter is None else converter.__qualname__,
            "const": getattr(action, "const", None),
        }
        if names and action.dest in options:
            row = options[action.dest]
            row["surface_spellings"].extend(names)
            row["aliases"].extend(names)
            row["value_shape"].setdefault("alternate_actions", []).append(
                {"spellings": names, **value_shape}
            )
            continue
        row = surface(
            "cli_option" if names else "cli_positional",
            f"{key}.{leaf}",
            names[0] if names else action.dest,
            origin,
            aliases=tuple(names[1:]),
            provenance=("explicit_cli", "default"),
            command_path=command,
            value_shape=value_shape,
        )
        if names:
            options[action.dest] = row
        rows.append(row)
    return rows


def mcp_launcher_parser(
    main: Callable[[], object], argv: list[str]
) -> argparse.ArgumentParser:
    from unittest.mock import patch

    from agent.cli_reference import capture_parser
    from agent.mcp_server import mcp

    with patch.object(mcp, "run") as transport:
        parser = capture_parser(main, argv)
    if parser is not None:
        return parser
    if not transport.called:
        raise ValueError(
            "MCP launcher reached neither argparse nor the stdio transport"
        )
    return argparse.ArgumentParser(add_help=False)


def cli_rows() -> list[dict]:
    from agent import __main__ as agent_main
    from agent.cli_reference import (
        _parser_for_command,
        capture_parser,
        discover_aliases,
        discover_subcommands,
    )

    if set(discover_subcommands()) != agent_main._SUBCOMMANDS:
        raise ValueError("argparse dispatch and public subcommand registry differ")
    aliases = discover_aliases()
    console_scripts = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))[
        "project"
    ]["scripts"]
    for name, (command, target) in CONSOLE_ALIASES.items():
        if console_scripts.get(name) != target or command not in agent_main._SUBCOMMANDS:
            raise ValueError(f"console alias target drift: {name}")

    def console_parser(name: str, target: str) -> argparse.ArgumentParser:
        module, entry = target.split(":")
        cli_main = getattr(import_module(module), entry)
        if target == "agent.mcp_server:main":
            return mcp_launcher_parser(cli_main, [name])
        parser = capture_parser(cli_main, [name])
        if parser is None:
            raise ValueError(f"console entry without argparse capture: {name}")
        return parser

    rows = []
    for command in sorted(agent_main._SUBCOMMANDS):
        spellings = [
            command,
            *(alias for alias, target in aliases.items() if target == command),
            *(name for name, (route, _) in CONSOLE_ALIASES.items() if route == command),
        ]
        parser = (
            mcp_launcher_parser(agent_main.main, ["agent", command])
            if command == "mcp-server"
            else _parser_for_command(command)
        )
        identity = (
            f"cli.{command.replace('-', '_')}",
            command,
            tuple(spellings),
            "agent/__main__.py",
        )
        command_rows = parser_rows(parser, *identity)
        for name, (route, target) in CONSOLE_ALIASES.items():
            if route != command:
                continue
            if parser_rows(console_parser(name, target), *identity) != command_rows:
                raise ValueError(f"console alias parser drift: {name}")
        rows.extend(command_rows)

    for name, target in sorted(console_scripts.items()):
        if name in CONSOLE_ALIASES:
            continue
        rows.extend(
            parser_rows(
                console_parser(name, target),
                f"cli.entry.{name.replace('-', '_')}",
                name,
                (name,),
                "pyproject.toml",
            )
        )
    return rows


def env_config_rows() -> list[dict]:
    from agent.config import AgentConfig, _AGENT_PRESETS
    from agent.env_reference import ENV_VARS

    registry = {var.name: var for var in ENV_VARS}
    if len(registry) != len(ENV_VARS):
        raise ValueError("duplicate environment registry name")
    expansions = {
        "MUMEI_AGENT_PRESET": _AGENT_PRESETS,
        "MUMEI_LLM_PROFILE": {
            profile: {
                "LLM_MODEL": values["model"],
                "LLM_MAX_TOKENS": values["llm_max_tokens"],
            }
            for profile, values in AgentConfig._LLM_PROFILES.items()
        },
    }
    expanded_names = {
        name
        for profiles in expansions.values()
        for values in profiles.values()
        for name in values
    }
    if expanded_names - registry.keys() or any(
        registry[name].sensitive for name in expanded_names
    ):
        raise ValueError(
            "preset expansion targets an unregistered or sensitive environment key"
        )
    rows = []
    by_field: dict[str, list] = {}
    for var in ENV_VARS:
        secret_policy = "presence_only" if var.sensitive else "not_sensitive"
        row = surface(
            "environment_variable",
            f"env.{var.name}",
            var.name,
            ("env_registry", "agent/env_reference.py"),
            provenance=("environment", "config_file", "default"),
            secret_value_policy=secret_policy,
            env_registry={
                "category": var.category,
                "default": "" if var.sensitive else var.default,
                "sensitive": var.sensitive,
                "description": var.description,
            },
            value_shape={"kind": var.kind, "config_field": var.config_field},
        )
        if var.name in expansions:
            profiles = expansions[var.name]
            row["profile_expansions"] = {
                profile: sorted(f"{NAMESPACE}.env.{name}" for name in values)
                for profile, values in profiles.items()
            }
            row["value_shape"]["preset_values"] = profiles
        if var.name in expanded_names:
            row["provenance_kinds"].append("profile_expansion")
        rows.append(row)
        if var.config_field is not None:
            by_field.setdefault(var.config_field, []).append(var)

    for name, entries in by_field.items():
        rows.append(
            surface(
                "config_key",
                f"config.{name}",
                name,
                ("config_report_registry", "agent/config_report.py"),
                provenance=("derived",),
                secret_value_policy="presence_only"
                if any(var.sensitive for var in entries)
                else "not_sensitive",
                value_shape={
                    "environment_refs": sorted(
                        f"{NAMESPACE}.env.{var.name}" for var in entries
                    ),
                    "agent_config_field": name in AgentConfig.__dataclass_fields__,
                },
            )
        )
    return rows


def mcp_rows() -> list[dict]:
    from agent.mcp_server import mcp

    rows = []
    origin = ("mcp_registered_signature", "agent/mcp_server.py")
    for tool in asyncio.run(mcp.list_tools()):
        schema = tool.input_schema
        properties = schema["properties"]
        required = schema.get("required", ())
        key = f"mcp.{tool.name}"
        rows.append(
            surface(
                "mcp_tool",
                key,
                tool.name,
                origin,
                provenance=("explicit_mcp",),
                value_shape={
                    "input_definitions": schema.get("$defs", {}),
                    "output_schema": tool.output_schema,
                },
            )
        )
        for name, prop in properties.items():
            rows.append(
                surface(
                    "mcp_parameter",
                    f"{key}.{name}",
                    name,
                    origin,
                    provenance=("explicit_mcp", "default"),
                    value_shape={"required": name in required, "schema": prop},
                )
            )
    return rows


def workflow_rows(workflow_path: Path = ROOT / WORKFLOW) -> list[dict]:
    import yaml

    workflow = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))
    steps = workflow.get("jobs", {}).get("verify", {}).get("steps", [])
    matches = [step for step in steps if step.get("id") == "verify"]
    if (
        len(matches) != 1
        or not isinstance(matches[0].get("run"), str)
        or not matches[0]["run"].strip()
    ):
        raise ValueError(
            "Verify Examples workflow binding target verify/verify is missing or ambiguous"
        )
    return [
        surface(
            "workflow_lane",
            "workflow.verify_examples.verify",
            "verify/verify",
            ("workflow_job_step", f"{WORKFLOW.as_posix()}#verify/verify"),
            provenance=("integration_injection",),
            value_shape={
                "execution_lane_instance_id": "verify-main",
                "workflow_condition": matches[0].get("if"),
                "step_body_sha256": sha256(
                    matches[0]["run"].encode("utf-8")
                ).hexdigest(),
            },
        )
    ]


def discover_rows(root: Path = ROOT) -> list[dict]:
    # Parser and MCP imports can read .env or initialize diagnostics. Never
    # inherit caller values or allow dotenv to load during static discovery.
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            "import json, sys; sys.path.insert(0, sys.argv[1]); "
            "from scripts.generate_option_surface_mapping import capture_rows; "
            "print(json.dumps(capture_rows(), allow_nan=False))",
            str(root),
        ],
        cwd=root,
        env={},
        capture_output=True,
        text=True,
        timeout=60,
    )
    if result.returncode:
        raise ValueError("static argparse/env/config/MCP/workflow discovery failed")
    return json.loads(result.stdout)


def capture_rows() -> list[dict]:
    from unittest.mock import patch

    with patch("dotenv.load_dotenv", return_value=False):
        return cli_rows() + env_config_rows() + mcp_rows() + workflow_rows()


def apply_annotations(rows: list[dict], annotations: dict) -> None:
    annotations_by_id = annotations["annotations"]
    discovered = {row["canonical_id"] for row in rows}
    missing = sorted(discovered - annotations_by_id.keys())
    stale = sorted(annotations_by_id.keys() - discovered)
    if missing or stale:
        raise ValueError(f"unannotated surfaces: {missing}; stale annotations: {stale}")
    for row in rows:
        annotation = annotations_by_id[row["canonical_id"]]
        for name, value in annotation.items():
            if name == "applicability":
                row[name] = row[name] | value
            elif (
                name == "secret_value_policy"
                and row[name] != "not_sensitive"
                and value not in {"redacted", "presence_only"}
            ):
                raise ValueError("cannot weaken a registry-sensitive value policy")
            else:
                row[name] = value


def build_mapping(
    rows: list[dict], annotations: dict, taxonomy: dict, contract: dict
) -> dict:
    apply_annotations(rows, annotations)
    rows.sort(key=lambda row: row["canonical_id"])
    return {
        "schema_version": "mumei.option-surface-mapping/v1",
        "mapping_revision": annotations["annotation_revision"],
        "producer_repo": "mumei-lang/mumei-agent",
        "taxonomy_ref": {
            "schema_version": taxonomy["schema_version"],
            "taxonomy_revision": taxonomy["taxonomy_revision"],
            "path": TAXONOMY.as_posix(),
        },
        "capability_contract_ref": {
            "schema_version": contract["schema_version"],
            "contract_revision": contract["contract_revision"],
            "path": CONTRACT.as_posix(),
        },
        "generated_by": "scripts/generate_option_surface_mapping.py",
        "generation_inputs": [
            {"kind": kind, "path": Path(path).as_posix()}
            for kind, path in (
                ("argparse_capture", "agent/__main__.py"),
                ("console_entry_points", "pyproject.toml"),
                ("env_registry", "agent/env_reference.py"),
                ("config_report_registry", "agent/config_report.py"),
                ("preset_sources", "agent/config.py"),
                ("mcp_registered_signature", "agent/mcp_server.py"),
                ("workflow_job_step", WORKFLOW),
                ("curated_annotations", ANNOTATIONS),
            )
        ],
        "canonical_id_compatibility": {
            "aliases": [
                {
                    "canonical_id": row["canonical_id"],
                    "canonical_spelling": row["spelling"],
                    "alias_spellings": row["aliases"],
                }
                for row in rows
                if row["aliases"]
            ],
            "deprecated_ids": [
                {"canonical_id": row["canonical_id"], "reason": row["exclusion_reason"]}
                for row in rows
                if row["lifecycle_state"] == "deprecated"
            ],
            "withdrawn_ids": list(WITHDRAWN_IDS),
        },
        "surfaces": rows,
    }


def render_human(mapping: dict) -> str:
    from agent.cli_reference import markdown_cell

    lines = [
        "<!-- Generated by `python scripts/generate_option_surface_mapping.py --write`; do not edit. -->",
        "",
        "# Mumei Agent option surface mapping",
        "",
        f"Machine-readable source: [`{MAPPING.as_posix()}`](../{MAPPING.as_posix()}).",
        "",
        "This is a static inventory, not proof that a setting applied during a run.",
        "Environment rows cover .env settings; config-key rows describe report fields derived",
        "from the environment registry. A deferred row is not usable as an assurance or policy pin.",
        "Runtime evidence, consumer policy, and curated adoption guidance are separate.",
        "",
        "The taxonomy and capability contract are pinned from [mumei at `0a36806b`](https://github.com/mumei-lang/mumei/tree/0a36806baf91e2cbf6445ea2c50a7f8c0457990e/conformance).",
        "To update the inventory, annotate each added surface in the [agent annotations](../inventory/mumei-agent-option-annotations.v1.json)",
        "and run `uv run --extra test python scripts/generate_option_surface_mapping.py --write`.",
        "Keep the argparse destination stable across spelling changes; aliases resolve to the original canonical ID.",
    ]
    for kind in sorted({row["surface_kind"] for row in mapping["surfaces"]}):
        lines.extend(
            [
                "",
                f"## {kind.replace('_', ' ').capitalize()}",
                "",
                "| Canonical ID | Spellings | State | Capabilities | Effect facets | Evidence roles | Applicability or exclusion |",
                "|---|---|---|---|---|---|---|",
            ]
        )
        for row in mapping["surfaces"]:
            if row["surface_kind"] != kind:
                continue
            state = row["inventory_state"]
            detail = row.get("exclusion_reason", row["applicability"]["condition"])
            values = (
                row["canonical_id"],
                ", ".join(row["surface_spellings"]),
                state,
                ", ".join(row["capabilities"]),
                ", ".join(row["effect_facets"]),
                ", ".join(row["evidence_identity_roles"]),
                detail,
            )
            lines.append(
                "| " + " | ".join(markdown_cell(value) for value in values) + " |"
            )
    return "\n".join([*lines, ""])


def render_json(mapping: dict) -> str:
    metadata = {key: value for key, value in mapping.items() if key != "surfaces"}
    rows = ",\n".join(
        "    " + json.dumps(row, ensure_ascii=False) for row in mapping["surfaces"]
    )
    return (
        json.dumps(metadata, indent=2, ensure_ascii=False)[:-2]
        + ',\n  "surfaces": [\n'
        + rows
        + "\n  ]\n}\n"
    )


def require_canonical_history(previous: dict, current: dict) -> None:
    previous_ids = {row["canonical_id"] for row in previous["surfaces"]}
    current_ids = {row["canonical_id"] for row in current["surfaces"]}
    previous_tombstones = previous["canonical_id_compatibility"]["withdrawn_ids"]
    current_tombstones = current["canonical_id_compatibility"]["withdrawn_ids"]
    missing = {row["canonical_id"] for row in previous_tombstones}
    missing.update(previous_ids - current_ids)
    missing.difference_update(row["canonical_id"] for row in current_tombstones)
    if missing:
        raise ValueError(
            f"removed canonical IDs require withdrawal tombstones: {', '.join(sorted(missing))}"
        )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--write", action="store_true")
    mode.add_argument("--check", action="store_true")
    args = parser.parse_args()
    try:
        taxonomy, contract, annotations = (
            load_json(ROOT / name) for name in (TAXONOMY, CONTRACT, ANNOTATIONS)
        )
        if errors := validate_annotations(annotations):
            raise ValueError("; ".join(errors))
        mapping = build_mapping(discover_rows(), annotations, taxonomy, contract)
        errors = validate_documents(taxonomy, contract, mapping, annotations)
        if errors:
            raise ValueError("; ".join(errors))
        outputs = {
            MAPPING: render_json(mapping),
            HUMAN: render_human(mapping),
        }
        if args.write:
            if (ROOT / MAPPING).exists():
                require_canonical_history(load_json(ROOT / MAPPING), mapping)
            for path, content in outputs.items():
                (ROOT / path).write_text(content, encoding="utf-8")
        else:
            stale = [
                str(path)
                for path, content in outputs.items()
                if not (ROOT / path).exists()
                or (ROOT / path).read_text(encoding="utf-8") != content
            ]
            if stale:
                raise ValueError(
                    f"stale projections: {', '.join(stale)}; regenerate with --write"
                )
    except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired) as exc:
        print(f"option surface mapping generation failed: {exc}", file=sys.stderr)
        return 1
    action = "generated" if args.write else "current"
    print(
        f"option surface mapping and docs are {action} ({len(mapping['surfaces'])} surfaces)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Closed validation for the pinned taxonomy and agent static surface mapping."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import jsonschema

ROOT = Path(__file__).resolve().parents[1]
TAXONOMY = Path("conformance/option-taxonomy.v1.json")
CONTRACT = Path("conformance/capability-contract.v1.json")
ANNOTATIONS = Path("inventory/mumei-agent-option-annotations.v1.json")
MAPPING = Path("inventory/mumei-agent-option-surface-mapping.v1.json")
TAXONOMY_REVISION = "2026-12-20"
CONTRACT_REVISION = "2026-12-20"


def load_json(path: Path):
    def unique_object(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("duplicate JSON property")
        return result

    def reject_constant(_):
        raise ValueError("non-finite JSON number")

    try:
        return json.loads(
            path.read_text(encoding="utf-8"),
            object_pairs_hook=unique_object,
            parse_constant=reject_constant,
        )
    except (UnicodeError, ValueError) as exc:
        raise ValueError(f"malformed JSON: {path.name}") from exc


def ids(items):
    return {item["id"] for item in items}


def schema_validate(schema: dict, document: dict, label: str) -> list[str]:
    errors = []
    for error in jsonschema.Draft202012Validator(schema).iter_errors(document):
        path = ".".join(str(part) for part in error.absolute_path) or "<root>"
        errors.append(f"malformed_mapping:{label}:{path}")
    return errors


def validate_taxonomy(taxonomy: dict, schema: dict) -> list[str]:
    if not isinstance(taxonomy, dict):
        return ["malformed_mapping:taxonomy:<root>"]
    if taxonomy.get("schema_version") != "mumei.option-taxonomy/v1":
        return ["unsupported_schema_version:taxonomy"]
    errors = schema_validate(schema, taxonomy, "taxonomy")
    if errors:
        return errors
    if taxonomy["taxonomy_revision"] != TAXONOMY_REVISION:
        return ["unsupported_taxonomy_revision"]
    roles = ids(taxonomy["evidence_identity_roles"])
    for facet in taxonomy["effect_facets"]:
        if not facet["facet_id"].startswith(facet["dimension"] + "."):
            errors.append("malformed_mapping:taxonomy:facet_dimension_mismatch")
        if facet["evidence_identity_role"] not in roles:
            errors.append("unknown_evidence_identity_role:taxonomy")
    if set(taxonomy["secret_value_rules"]) != ids(taxonomy["secret_value_policies"]):
        errors.append("malformed_mapping:taxonomy:secret_rule_vocabulary_mismatch")
    duplicates = len(taxonomy["effect_facets"]) != len(
        {f["facet_id"] for f in taxonomy["effect_facets"]}
    )
    if duplicates:
        errors.append("malformed_mapping:taxonomy:duplicate_facet")
    return errors


def validate_capability_contract(
    contract: dict, schema: dict, taxonomy: dict
) -> list[str]:
    if not isinstance(contract, dict):
        return ["malformed_mapping:capability_contract:<root>"]
    if contract.get("schema_version") != "mumei.capability-contract/v1":
        return ["unsupported_schema_version:capability_contract"]
    errors = schema_validate(schema, contract, "capability_contract")
    if errors:
        return errors
    if contract["contract_revision"] != CONTRACT_REVISION:
        return ["unsupported_capability_contract_revision"]
    if contract["taxonomy_ref"]["taxonomy_revision"] != taxonomy["taxonomy_revision"]:
        return ["unsupported_taxonomy_revision:capability_contract_ref"]
    boundary_ids = ids(taxonomy["trust_boundary_kinds"])
    capability_id_list = [cap["capability_id"] for cap in contract["capabilities"]]
    if len(capability_id_list) != len(set(capability_id_list)):
        errors.append("malformed_mapping:capability_contract:duplicate_capability_id")
    capability_ids = set(capability_id_list)
    for cap in contract["capabilities"]:
        unknown = sorted(set(cap["trust_boundaries"]) - boundary_ids)
        if unknown:
            errors.append("unknown_trust_boundary:capability_contract")
        output_names = {output["name"] for output in cap["outputs"]}
        if any(artifact not in output_names for artifact in cap["evidence_artifacts"]):
            errors.append(
                "malformed_mapping:capability_contract:evidence_artifact_not_output"
            )
    for binding in contract["lane_bindings"]:
        if binding["capability_id"] not in capability_ids:
            errors.append("unknown_capability_id:lane_binding")
    lane_ids = [
        binding["execution_lane_instance_id"] for binding in contract["lane_bindings"]
    ]
    if len(lane_ids) != len(set(lane_ids)):
        errors.append("malformed_mapping:capability_contract:duplicate_lane_binding")
    return errors


def validate_mapping(
    mapping: dict, schema: dict, taxonomy: dict, contract: dict
) -> list[str]:
    if not isinstance(mapping, dict):
        return ["malformed_mapping:surface_mapping:<root>"]
    if mapping.get("schema_version") != "mumei.option-surface-mapping/v1":
        return ["unsupported_schema_version:surface_mapping"]
    errors = schema_validate(schema, mapping, "surface_mapping")
    if errors:
        return errors
    if mapping["taxonomy_ref"]["path"] != TAXONOMY.as_posix():
        errors.append("malformed_mapping:taxonomy_ref:path")
    if mapping["capability_contract_ref"]["path"] != CONTRACT.as_posix():
        errors.append("malformed_mapping:capability_contract_ref:path")
    if mapping["taxonomy_ref"]["schema_version"] != taxonomy["schema_version"]:
        errors.append("unsupported_schema_version:taxonomy_ref")
    if mapping["taxonomy_ref"]["taxonomy_revision"] != taxonomy["taxonomy_revision"]:
        errors.append("unsupported_taxonomy_revision")
    if (
        mapping["capability_contract_ref"]["schema_version"]
        != contract["schema_version"]
    ):
        errors.append("unsupported_schema_version:capability_contract_ref")
    if (
        mapping["capability_contract_ref"]["contract_revision"]
        != contract["contract_revision"]
    ):
        errors.append("unsupported_capability_contract_revision")

    valid_surface_kinds = ids(taxonomy["surface_kinds"])
    valid_lifecycle = ids(taxonomy["lifecycle_states"])
    valid_stability = ids(taxonomy["stability_states"])
    valid_provenance = ids(taxonomy["provenance_kinds"])
    valid_applicability = ids(taxonomy["applicability_states"])
    valid_secret = ids(taxonomy["secret_value_policies"])
    valid_roles = ids(taxonomy["evidence_identity_roles"])
    valid_facets = {facet["facet_id"] for facet in taxonomy["effect_facets"]}
    facet_roles = {
        facet["facet_id"]: facet["evidence_identity_role"]
        for facet in taxonomy["effect_facets"]
    }
    valid_capabilities = {cap["capability_id"] for cap in contract["capabilities"]}
    valid_inventory_states = ids(taxonomy["inventory_states"])

    canonical_ids = [row["canonical_id"] for row in mapping["surfaces"]]
    surface_ids = [row["surface_id"] for row in mapping["surfaces"]]
    compatibility = mapping["canonical_id_compatibility"]
    if len(canonical_ids) != len(set(canonical_ids)):
        errors.append("malformed_mapping:surface_mapping:duplicate_canonical_id")
    if len(surface_ids) != len(set(surface_ids)):
        errors.append("malformed_mapping:surface_mapping:duplicate_surface_id")

    alias_ids = [entry["canonical_id"] for entry in compatibility["aliases"]]
    if len(alias_ids) != len(set(alias_ids)):
        errors.append("malformed_mapping:compatibility:duplicate_alias_target")
    rows_by_canonical_id = dict(zip(canonical_ids, mapping["surfaces"], strict=True))
    for entry in compatibility["aliases"]:
        target = rows_by_canonical_id.get(entry["canonical_id"])
        if target is None:
            errors.append("unknown_canonical_id:compatibility_alias")
            continue
        if target["surface_kind"] not in {"cli_command", "cli_option"}:
            errors.append("malformed_mapping:compatibility:alias_target_not_cli")
        if entry["canonical_spelling"] != target["spelling"]:
            errors.append("malformed_mapping:compatibility:canonical_spelling_mismatch")
        if entry["alias_spellings"] != target["aliases"]:
            errors.append("malformed_mapping:compatibility:alias_spelling_mismatch")
        if entry["canonical_spelling"] in entry["alias_spellings"]:
            errors.append(
                "malformed_mapping:compatibility:canonical_spelling_repeated_as_alias"
            )
    lifecycle_entries = compatibility["deprecated_ids"] + compatibility["withdrawn_ids"]
    lifecycle_ids = [entry["canonical_id"] for entry in lifecycle_entries]
    if len(lifecycle_ids) != len(set(lifecycle_ids)):
        errors.append("malformed_mapping:compatibility:duplicate_lifecycle_id")
    for entry in lifecycle_entries:
        replacement = entry.get("replacement_canonical_id")
        if replacement is not None and replacement not in canonical_ids:
            errors.append("unknown_canonical_id:compatibility_replacement")
    if {entry["canonical_id"] for entry in compatibility["withdrawn_ids"]} & set(
        canonical_ids
    ):
        errors.append("malformed_mapping:compatibility:withdrawn_id_still_inventoried")
    if set(alias_ids) != {
        row["canonical_id"] for row in mapping["surfaces"] if row["aliases"]
    }:
        errors.append("malformed_mapping:compatibility:missing_alias_entry")
    if {entry["canonical_id"] for entry in compatibility["deprecated_ids"]} != {
        row["canonical_id"]
        for row in mapping["surfaces"]
        if row["lifecycle_state"] == "deprecated"
    }:
        errors.append("malformed_mapping:compatibility:deprecated_lifecycle_mismatch")
    lane_bindings = {
        lane["execution_lane_instance_id"]: lane["capability_id"]
        for lane in contract["lane_bindings"]
    }
    env_ids = {
        row["canonical_id"]
        for row in mapping["surfaces"]
        if row["surface_kind"] == "environment_variable"
    }

    for row in mapping["surfaces"]:
        if row["surface_spellings"] != [row["spelling"], *row["aliases"]]:
            errors.append("malformed_mapping:surface_mapping:inconsistent_spellings")
        if not row["canonical_id"].startswith("mumei_agent."):
            errors.append("unknown_canonical_id:namespace")
        if row["surface_kind"] not in valid_surface_kinds:
            errors.append("unknown_surface_kind")
        if row["lifecycle_state"] not in valid_lifecycle:
            errors.append("unknown_lifecycle_state")
        if row["stability_state"] not in valid_stability:
            errors.append("unknown_stability_state")
        if row["inventory_state"] not in valid_inventory_states:
            errors.append("unknown_inventory_state")
        if row["secret_value_policy"] not in valid_secret:
            errors.append("unknown_secret_value_policy")
        if row["applicability"]["state"] not in valid_applicability:
            errors.append("unknown_applicability_state")
        if set(row["provenance_kinds"]) - valid_provenance:
            errors.append("unknown_provenance_kind")
        if set(row["evidence_identity_roles"]) - valid_roles:
            errors.append("unknown_evidence_identity_role")
        if set(row["effect_facets"]) - valid_facets:
            errors.append("unknown_effect_facet")
        if set(row["capabilities"]) - valid_capabilities:
            errors.append("unknown_capability_id")
        if set(row["applicability"]["applicable_capabilities"]) - valid_capabilities:
            errors.append("unknown_capability_id:applicability")
        if (
            set(row["applicability"]["not_applicable_capabilities"])
            - valid_capabilities
        ):
            errors.append("unknown_capability_id:applicability")
        if any(
            ref not in canonical_ids
            for ref in row["applicability"].get("applicable_surface_refs", [])
        ):
            errors.append("unknown_canonical_id:applicability_surface_ref")
        if any(
            ref not in canonical_ids
            for ref in row["applicability"].get("not_applicable_surface_refs", [])
        ):
            errors.append("unknown_canonical_id:applicability_surface_ref")
        if (
            row["inventory_state"] != "inventoried"
            and not row.get("exclusion_reason", "").strip()
        ):
            errors.append("malformed_mapping:excluded_surface_without_reason")
        if row["inventory_state"] != (
            "inventoried"
            if row["lifecycle_state"] == "active"
            else row["lifecycle_state"]
        ):
            errors.append("malformed_mapping:inconsistent_lifecycle")
        if row["surface_kind"] == "environment_variable":
            if "env_registry" not in row:
                errors.append("malformed_mapping:missing_environment_registry")
            elif row["env_registry"]["sensitive"] and (
                row["secret_value_policy"] not in {"redacted", "presence_only"}
                or row["env_registry"]["default"]
            ):
                errors.append("malformed_mapping:unsafe_environment_secret")

        if row["surface_kind"] == "workflow_lane":
            lane = row.get("value_shape", {}).get("execution_lane_instance_id")
            if not isinstance(lane, str) or lane not in lane_bindings:
                errors.append("unknown_execution_lane_instance_id")
            elif row["capabilities"] != [lane_bindings[lane]]:
                errors.append("malformed_mapping:lane_capability_mismatch")

        if row["surface_kind"] == "config_key":
            refs = row.get("value_shape", {}).get("environment_refs")
            if (
                not isinstance(refs, list)
                or not refs
                or any(not isinstance(ref, str) or ref not in env_ids for ref in refs)
            ):
                errors.append("unknown_canonical_id:config_environment_ref")
            elif any(
                rows_by_canonical_id[ref]["secret_value_policy"] != "not_sensitive"
                for ref in refs
            ):
                if row["secret_value_policy"] not in {"redacted", "presence_only"}:
                    errors.append("malformed_mapping:unsafe_config_secret")

        nonsemantic_roles = {"none", "operational_only"}
        semantic_roles = set(row["evidence_identity_roles"]) - nonsemantic_roles
        represented_roles = {
            facet_roles[facet] for facet in row["effect_facets"] if facet in facet_roles
        } - nonsemantic_roles
        if row["inventory_state"] == "deferred":
            semantic_roles.discard("unknown")
        if semantic_roles != represented_roles or (
            row["inventory_state"] in {"inventoried", "deprecated"}
            and row["applicability"]["state"] == "unknown"
        ):
            errors.append("unmapped_evidence_affecting_surface")
        if (
            row["lifecycle_state"] == "withdrawn"
            and row["inventory_state"] == "inventoried"
        ):
            errors.append("withdrawn_canonical_id")
        for expanded_ids in row.get("profile_expansions", {}).values():
            if any(expanded_id not in canonical_ids for expanded_id in expanded_ids):
                errors.append("unknown_canonical_id:profile_expansion")
    return errors


def canonical_row(mapping: dict, canonical_id: str) -> tuple[dict | None, str | None]:
    """Resolve an interpretable canonical ID in a previously validated mapping."""
    withdrawn = {
        entry["canonical_id"]
        for entry in mapping.get("canonical_id_compatibility", {}).get(
            "withdrawn_ids", []
        )
    }
    if canonical_id in withdrawn:
        return None, "withdrawn_canonical_id"
    rows = [row for row in mapping["surfaces"] if row["canonical_id"] == canonical_id]
    if not rows:
        return None, "unknown_canonical_id"
    if len(rows) != 1:
        return None, "duplicate_canonical_id"
    row = rows[0]
    if row["lifecycle_state"] == "withdrawn":
        return None, "withdrawn_canonical_id"
    if row["inventory_state"] not in {"inventoried", "deprecated"}:
        return None, "unavailable_canonical_id"
    return row, None


def validate_annotations(annotations: dict, root: Path = ROOT) -> list[str]:
    if not isinstance(annotations, dict):
        return ["malformed_mapping:annotations:<root>"]
    if annotations.get("schema_version") != "mumei.option-surface-annotations/v1":
        return ["unsupported_schema_version:annotations"]
    errors = schema_validate(
        load_json(root / "schema/option-surface-annotations.schema.json"),
        annotations,
        "annotations",
    )
    if not errors and any(
        not {"effect_facets", "evidence_identity_roles"}.issubset(annotation)
        for annotation in annotations["annotations"].values()
    ):
        errors.append("malformed_mapping:annotation_missing_effect_classification")
    return errors


def validate_documents(
    taxonomy: dict,
    contract: dict,
    mapping: dict,
    annotations: dict,
    root: Path = ROOT,
) -> list[str]:
    errors = []
    taxonomy_errors = validate_taxonomy(
        taxonomy, load_json(root / "schema/option-taxonomy.schema.json")
    )
    errors.extend(taxonomy_errors)
    if taxonomy_errors:
        return sorted(set(errors))
    contract_errors = validate_capability_contract(
        contract,
        load_json(root / "schema/capability-contract.schema.json"),
        taxonomy,
    )
    errors.extend(contract_errors)
    if contract_errors:
        return sorted(set(errors))
    errors.extend(validate_annotations(annotations, root))
    errors.extend(
        validate_mapping(
            mapping,
            load_json(root / "schema/option-surface-mapping.schema.json"),
            taxonomy,
            contract,
        )
    )
    if errors:
        return sorted(set(errors))
    if mapping["mapping_revision"] != annotations["annotation_revision"]:
        errors.append("malformed_mapping:annotation_revision_mismatch")
    mapping_ids = {row["canonical_id"] for row in mapping["surfaces"]}
    annotation_ids = annotations["annotations"].keys()
    if annotation_ids - mapping_ids:
        errors.append("unknown_canonical_id:annotation")
    if mapping_ids - annotation_ids:
        errors.append("unmapped_evidence_affecting_surface:missing_annotation")
    return sorted(set(errors))


def validate_all(root: Path = ROOT) -> list[str]:
    from scripts.generate_option_surface_mapping import build_mapping, discover_rows

    taxonomy, contract, mapping, annotations = (
        load_json(root / path) for path in (TAXONOMY, CONTRACT, MAPPING, ANNOTATIONS)
    )
    errors = validate_documents(taxonomy, contract, mapping, annotations, root)
    if errors:
        return errors
    expected = build_mapping(discover_rows(root), annotations, taxonomy, contract)
    # Compare serialized JSON rather than Python values (e.g. False equals 0).
    if json.dumps(mapping, sort_keys=True) != json.dumps(expected, sort_keys=True):
        return ["stale_static_surface_mapping"]
    return []


def main() -> int:
    try:
        errors = validate_all()
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        errors = [str(exc)]
    if errors:
        print("option mapping validation failed:", file=sys.stderr)
        for error in errors:
            print(f"- {error}", file=sys.stderr)
        return 1
    print(
        "option taxonomy, capability contract, annotations, and static mapping validation passed"
    )
    return 0


if __name__ == "__main__":
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    raise SystemExit(main())

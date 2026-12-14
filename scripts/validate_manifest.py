#!/usr/bin/env python3
"""Validate workspace/manifest.json using only the Python standard library.

Rules (see workspace/README.md):
- schema_version must be 1.
- combination.status is "candidate" or "verified". A verified combination
  must carry non-empty verification_evidence; a candidate must not claim any.
- Each component requires name, source_url, object_format, commit,
  contract_locations, required_capabilities, tool_versions (must include
  "rust"), and specification_links.
- object_format is "sha1" (40 lowercase hex chars) or "sha256" (64).
  Mutable references such as branch names are rejected: the commit field
  must be a full object ID and branch/ref fields are not allowed.
- Component names and source URLs must be unique.
- Unknown fields are rejected so typos cannot silently drop requirements.
"""

import json
import re
import sys
from pathlib import Path

TOP_FIELDS = {"schema_version", "combination", "components"}
COMBINATION_FIELDS = {"status", "verification_evidence"}
COMPONENT_REQUIRED = {
    "name",
    "source_url",
    "object_format",
    "commit",
    "contract_locations",
    "required_capabilities",
    "tool_versions",
    "specification_links",
}
COMPONENT_OPTIONAL = {"optional_capabilities"}
HEX = re.compile(r"\A[0-9a-f]+\Z")
LENGTHS = {"sha1": 40, "sha256": 64}


def _non_empty_str_list(value):
    return (
        isinstance(value, list)
        and len(value) > 0
        and all(isinstance(item, str) and item.strip() for item in value)
    )


def validate(data):
    errors = []
    if not isinstance(data, dict):
        return ["manifest must be a JSON object"]

    unknown = set(data) - TOP_FIELDS
    if unknown:
        errors.append(f"unknown top-level fields: {sorted(unknown)}")
    for field in TOP_FIELDS - set(data):
        errors.append(f"missing required top-level field: {field}")
    if data.get("schema_version") != 1:
        errors.append("schema_version must be 1")

    combination = data.get("combination")
    if not isinstance(combination, dict):
        errors.append("combination must be an object")
    else:
        unknown = set(combination) - COMBINATION_FIELDS
        if unknown:
            errors.append(f"unknown combination fields: {sorted(unknown)}")
        status = combination.get("status")
        evidence = combination.get("verification_evidence")
        if status not in ("candidate", "verified"):
            errors.append("combination.status must be 'candidate' or 'verified'")
        elif status == "verified" and not _non_empty_str_list(evidence):
            errors.append(
                "verified combination requires non-empty verification_evidence"
            )
        elif status == "candidate" and evidence:
            errors.append("candidate combination must not claim verification_evidence")

    components = data.get("components")
    if not isinstance(components, list) or not components:
        errors.append("components must be a non-empty list")
        return errors

    names = []
    urls = []
    for index, component in enumerate(components):
        where = f"components[{index}]"
        if not isinstance(component, dict):
            errors.append(f"{where} must be an object")
            continue
        label = component.get("name", where)
        where = f"component {label!r}"

        unknown = set(component) - COMPONENT_REQUIRED - COMPONENT_OPTIONAL
        if unknown:
            errors.append(f"{where}: unknown fields: {sorted(unknown)}")
        for field in COMPONENT_REQUIRED - set(component):
            errors.append(f"{where}: missing required field: {field}")
        for field in ("branch", "ref"):
            if field in component:
                errors.append(f"{where}: mutable reference field not allowed: {field}")

        name = component.get("name")
        if not (isinstance(name, str) and name.strip()):
            errors.append(f"{where}: name must be a non-empty string")
        else:
            names.append(name)

        url = component.get("source_url")
        if not (isinstance(url, str) and url.startswith("https://")):
            errors.append(f"{where}: source_url must be an https URL")
        else:
            urls.append(url.rstrip("/"))

        fmt = component.get("object_format")
        commit = component.get("commit")
        if fmt not in LENGTHS:
            errors.append(f"{where}: object_format must be 'sha1' or 'sha256'")
        elif not isinstance(commit, str) or not HEX.match(commit or ""):
            errors.append(
                f"{where}: commit must be a full lowercase hex object ID, "
                f"not a mutable reference: {commit!r}"
            )
        elif len(commit) != LENGTHS[fmt]:
            errors.append(
                f"{where}: commit length {len(commit)} does not match "
                f"object_format {fmt} (expected {LENGTHS[fmt]})"
            )

        for field in ("contract_locations", "required_capabilities", "specification_links"):
            if field in component and not _non_empty_str_list(component[field]):
                errors.append(f"{where}: {field} must be a non-empty list of strings")
        if "optional_capabilities" in component and not _non_empty_str_list(
            component["optional_capabilities"]
        ):
            errors.append(f"{where}: optional_capabilities must be a non-empty list of strings")

        links = component.get("specification_links")
        if isinstance(links, list):
            for link in links:
                if not (isinstance(link, str) and link.startswith("https://")):
                    errors.append(f"{where}: specification_links must be https URLs")

        tools = component.get("tool_versions")
        if not isinstance(tools, dict) or not tools:
            errors.append(f"{where}: tool_versions must be a non-empty object")
        else:
            if "rust" not in tools:
                errors.append(f"{where}: tool_versions must include 'rust'")
            for tool, version in tools.items():
                if not (isinstance(tool, str) and tool.strip()):
                    errors.append(f"{where}: tool_versions keys must be non-empty strings")
                if not (isinstance(version, str) and version.strip()):
                    errors.append(f"{where}: tool_versions.{tool} must be a non-empty string")

    if len(names) != len(set(names)):
        errors.append("duplicate component names")
    if len(urls) != len(set(urls)):
        errors.append("duplicate source URLs")
    return errors


def main(argv):
    path = Path(argv[1]) if len(argv) > 1 else Path("workspace/manifest.json")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"error: cannot read manifest {path}: {exc}", file=sys.stderr)
        return 1
    errors = validate(data)
    if errors:
        for error in errors:
            print(f"error: {error}", file=sys.stderr)
        return 1
    print(f"manifest valid: {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))

"""Compare YNAB's live OpenAPI spec with the operations and pinned SDK behind the CLI.

The test suite can only compare the catalog with the installed SDK, so it stays green
however far YNAB moves ahead. This reads the published spec and exits 1 on any difference
in operations, parameters, fields, enum values or field descriptions. Descriptions count
because YNAB changes a field's rules by rewording it. The usual fix is an SDK upgrade.
"""

import argparse
import re
import sys
from enum import Enum
from pathlib import Path

import urllib3
import yaml
import ynab

from ynab_cli.api_registry import ENDPOINTS

SPEC_URL = "https://api.ynab.com/papi/open_api_spec.yaml"


def snake(name: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower()


def text(value: str | None) -> str:
    return " ".join((value or "").split())


def properties(schema: dict, schemas: dict) -> dict:
    """A schema's own properties plus those it inherits through allOf."""
    found = dict(schema.get("properties", {}))
    for part in schema.get("allOf", []):
        if "$ref" in part:
            part = schemas[part["$ref"].rsplit("/", 1)[-1]]
        found |= properties(part, schemas)
    return found


def operation_drift(spec: dict) -> list[str]:
    live = {
        snake(operation["operationId"]): operation
        for path in spec["paths"].values()
        for operation in path.values()
        if isinstance(operation, dict) and "operationId" in operation
    }
    current = {name for name, operation in live.items() if not operation.get("deprecated")}
    found = [f"new operation: {name}" for name in sorted(current - ENDPOINTS.keys())]
    found += [f"retired operation: {name}" for name in sorted(ENDPOINTS.keys() - current)]
    for name in sorted(current & ENDPOINTS.keys()):
        spec_names = {parameter["name"] for parameter in live[name].get("parameters", [])}
        cli_names = set(ENDPOINTS[name].parameters) - {ENDPOINTS[name].body_parameter}
        found += [
            f"parameter differs: {name}.{parameter}" for parameter in sorted(spec_names ^ cli_names)
        ]
    return found


def schema_drift(spec: dict) -> list[str]:
    schemas = spec["components"]["schemas"]
    found = []
    for name, schema in sorted(schemas.items()):
        model = getattr(ynab, name, None)
        if model is None:
            # The SDK generator inlines schemas that are neither objects nor enums.
            if properties(schema, schemas) or "enum" in schema:
                found.append(f"new schema: {name}")
        elif issubclass(model, Enum):
            if {item.value for item in model} != set(schema["enum"]) - {None}:
                found.append(f"enum values differ: {name}")
        else:
            live = properties(schema, schemas)
            fields = {field.alias or key: field for key, field in model.model_fields.items()}
            found += [f"field differs: {name}.{key}" for key in sorted(live.keys() ^ fields.keys())]
            found += [
                f"description differs: {name}.{key}"
                for key in sorted(live.keys() & fields.keys())
                if "$ref" not in live[key]
                and text(live[key].get("description")) != text(fields[key].description)
            ]
    return found


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--spec", type=Path, help="Read a saved spec instead of the live one.")
    args = parser.parse_args()
    if args.spec:
        content = args.spec.read_text()
    else:
        response = urllib3.request("GET", SPEC_URL, timeout=30.0, retries=3)
        if response.status != 200:
            sys.exit(f"Cannot read {SPEC_URL}: HTTP {response.status}")
        content = response.data.decode()
    spec = yaml.safe_load(content)
    found = operation_drift(spec) + schema_drift(spec)
    print(f"YNAB API {spec['info']['version']}: {len(found)} differences")
    print("\n".join(found))
    if found:
        sys.exit("Read https://api.ynab.com/#changelog, then follow docs/maintenance.md.")


if __name__ == "__main__":
    main()

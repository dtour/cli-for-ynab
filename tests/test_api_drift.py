import json

import pytest
from api_drift import main, operation_drift, schema_drift

from ynab_cli.api_registry import ENDPOINTS


@pytest.fixture
def spec():
    """A spec that agrees with the catalog, plus three schemas that agree with the SDK."""
    paths = {}
    for name, endpoint in ENDPOINTS.items():
        first, *rest = name.split("_")
        paths[f"/{name}"] = {
            "summary": "ignored",
            "post": {
                "operationId": first + "".join(word.title() for word in rest),
                "parameters": [
                    {"name": key} for key in endpoint.parameters if key != endpoint.body_parameter
                ],
            },
        }
    schemas = {
        "SaveMonthCategory": {
            "properties": {
                "budgeted": {"description": "Assigned\n  (budgeted) amount in milliunits format"}
            }
        },
        "PatchMonthCategoryWrapper": {
            "allOf": [
                {"properties": {"category": {"$ref": "#/components/schemas/SaveMonthCategory"}}}
            ]
        },
        "PayeeCategorization": {"enum": ["history", "fixed", "none"]},
        "TransactionFlagName": {"type": "string"},
    }
    return {
        "info": {"version": "1.0.0"},
        "paths": paths,
        "components": {"schemas": schemas},
    }


def test_matching_spec_reports_nothing(spec):
    assert operation_drift(spec) == []
    assert schema_drift(spec) == []


def test_operation_changes_are_reported(spec):
    spec["paths"]["/new"] = {"post": {"operationId": "snoozeTarget"}}
    spec["paths"]["/get_user"]["post"]["deprecated"] = True
    spec["paths"]["/delete_payee"]["post"]["parameters"].append({"name": "force"})
    assert operation_drift(spec) == [
        "new operation: snooze_target",
        "retired operation: get_user",
        "parameter differs: delete_payee.force",
    ]


def test_schema_changes_are_reported(spec):
    schemas = spec["components"]["schemas"]
    schemas["SaveMonthCategory"]["properties"]["budgeted"]["description"] = "Now in cents"
    schemas["SaveMonthCategory"]["properties"]["snoozed"] = {"type": "boolean"}
    schemas["PayeeCategorization"]["enum"].append("smart")
    schemas["Snooze"] = {"properties": {"until": {"type": "string"}}}
    assert schema_drift(spec) == [
        "enum values differ: PayeeCategorization",
        "field differs: SaveMonthCategory.snoozed",
        "description differs: SaveMonthCategory.budgeted",
        "new schema: Snooze",
    ]


def test_exit_status_reflects_drift(spec, tmp_path, monkeypatch, capsys):
    path = tmp_path / "spec.yaml"
    monkeypatch.setattr("sys.argv", ["api_drift.py", "--spec", str(path)])
    path.write_text(json.dumps(spec))
    main()
    assert "0 differences" in capsys.readouterr().out
    spec["paths"]["/new"] = {"post": {"operationId": "snoozeTarget"}}
    path.write_text(json.dumps(spec))
    with pytest.raises(SystemExit) as error:
        main()
    assert error.value.code


def test_nested_objects_and_inline_enums_are_compared(spec):
    schemas = spec["components"]["schemas"]
    schemas["SaveCategory"] = {
        "properties": {"goal_frequency": {"enum": ["monthly", "weekly", "yearly", "quarterly"]}}
    }
    payee = {"$ref": "#/components/schemas/Payee"}
    schemas["PayeeResponse"] = {
        "properties": {"data": {"properties": {"payee": payee, "merged": {"type": "boolean"}}}}
    }
    found = schema_drift(spec)
    assert "new enum value: SaveCategory.goal_frequency=quarterly" in found
    assert not any("goal_frequency=yearly" in line for line in found)
    assert "field differs: PayeeResponseData.merged" in found

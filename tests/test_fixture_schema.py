"""Validate the demo account's flows against Klaviyo's published OpenAPI schema.

This keeps the fixtures honest: if the demo used a field or enum value Klaviyo does not
accept, this test fails. The spec is downloaded once and cached; the test is skipped when
offline. OpenAPI 3.0 specifics (``nullable``, ``oneOf`` overlaps) are converted to JSON Schema.
"""

from __future__ import annotations

import json
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from windtunnel.fixes import to_create_definition
from windtunnel.snapshot import AccountSnapshot

SPEC_URL = "https://raw.githubusercontent.com/klaviyo/openapi/main/openapi/stable.json"
CACHE = Path.home() / ".cache" / "flow-wind-tunnel" / "klaviyo-openapi-stable.json"

jsonschema = pytest.importorskip("jsonschema")


def _spec() -> dict[str, Any]:
    if not CACHE.exists():
        try:
            CACHE.parent.mkdir(parents=True, exist_ok=True)
            with urllib.request.urlopen(SPEC_URL, timeout=30) as resp:
                CACHE.write_bytes(resp.read())
        except OSError as exc:  # pragma: no cover - offline
            pytest.skip(f"Klaviyo OpenAPI spec unavailable: {exc}")
    data: dict[str, Any] = json.loads(CACHE.read_text(encoding="utf-8"))
    return data


def _to_json_schema(node: Any) -> Any:
    if isinstance(node, list):
        return [_to_json_schema(x) for x in node]
    if not isinstance(node, dict):
        return node
    out = {
        k: _to_json_schema(v)
        for k, v in node.items()
        if k not in ("nullable", "example", "examples", "readOnly", "writeOnly")
    }
    if "$ref" in out:
        out["$ref"] = out["$ref"].replace("#/components/schemas/", "#/$defs/")
    if "oneOf" in out:  # several Klaviyo filter schemas overlap; anyOf keeps validation sound
        out["anyOf"] = out.pop("oneOf")
    if node.get("nullable"):
        return {"anyOf": [out, {"type": "null"}]}
    return out


@pytest.fixture(scope="module")
def validator() -> Any:
    spec = _spec()
    defs = {name: _to_json_schema(schema) for name, schema in spec["components"]["schemas"].items()}
    schema = {"$defs": defs, "$ref": "#/$defs/FlowDefinition"}
    return jsonschema.Draft202012Validator(schema)


@pytest.mark.usefixtures("validator")
def test_spec_version_matches_client() -> None:
    from windtunnel.klaviyo import API_REVISION

    assert _spec()["info"]["version"] == API_REVISION


def test_demo_flows_match_klaviyo_schema(validator: Any, demo_snapshot: AccountSnapshot) -> None:
    for flow in demo_snapshot.flows:
        errors = sorted(validator.iter_errors(flow.definition), key=lambda e: list(e.path))
        assert not errors, f"{flow.name}: {errors[0].message} at {list(errors[0].path)}"


def test_fixed_and_create_definitions_match_schema(
    validator: Any, demo_snapshot: AccountSnapshot
) -> None:
    from conftest import START

    from windtunnel.analysis import Policy
    from windtunnel.engine import SimConfig
    from windtunnel.plan import build_scenarios, plan_fixes

    scenario = build_scenarios(demo_snapshot, START, 14, 300, [3])[0]
    plan = plan_fixes(demo_snapshot, scenario, SimConfig(start=START, days=14), Policy())
    assert plan.applied
    for flow in plan.fixed_snapshot.flows:
        for definition in (flow.definition, to_create_definition(flow.definition)):
            errors = list(validator.iter_errors(definition))
            assert not errors, f"{flow.name}: {errors[0].message}"


def test_verification_flows_match_schema(validator: Any) -> None:
    """The flows scripts/build_test_flows.py creates in a live account (docs/VERIFY.md)."""
    import importlib.util
    from pathlib import Path

    path = Path(__file__).parent.parent / "scripts" / "build_test_flows.py"
    spec = importlib.util.spec_from_file_location("build_test_flows", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    metrics = {"Viewed Product": "M1", "Started Checkout": "M2", "Placed Order": "M3"}
    sender = {"from_email": "me@example.com", "from_label": "Me"}
    defs = module.verify_flow_definitions(metrics, "L1", "L2", "T1", sender)
    assert set(defs) == {"WT Welcome", "WT Browse", "WT Checkout", "WT Birthday"}
    for name, definition in defs.items():
        create = to_create_definition(definition)
        for candidate in (definition, create):
            errors = list(validator.iter_errors(candidate))
            assert not errors, f"{name}: {errors[0].message} at {list(errors[0].path)}"
        statuses = [a["data"].get("status") for a in create["actions"] if "status" in a["data"]]
        assert statuses and set(statuses) == {"draft"}


def test_ab_test_copy_matches_schema(validator: Any) -> None:
    from test_pipeline import ab_test_action

    from windtunnel.fixes import to_create_definition

    definition = {
        "triggers": [{"type": "metric", "id": "M2"}],
        "profile_filter": None,
        "actions": [ab_test_action("live")],
        "entry_action_id": "ab",
    }
    errors = list(validator.iter_errors(to_create_definition(definition)))
    assert not errors, f"{errors[0].message} at {list(errors[0].path)}"

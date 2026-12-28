"""The live rule-test flows (scripts/build_rule_tests.py): valid, all draft, fully simulated."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

from test_fixture_schema import validator  # noqa: F401  (fixture)

from windtunnel.fixes import to_create_definition

sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))
import build_rule_tests as rules

T0 = 1798570800  # 2026-12-29 11:00 in Los Angeles


def _statuses(node: Any) -> list[str]:
    if isinstance(node, dict):
        own = [node["status"]] if "status" in node else []
        return own + [s for v in node.values() for s in _statuses(v)]
    return [s for v in node for s in _statuses(v)] if isinstance(node, list) else []


def test_flows_match_klaviyos_schema_and_are_created_as_drafts(validator: Any) -> None:  # noqa: F811
    snapshot, _ = rules.offline_snapshot()
    assert len(snapshot.flows) == 18
    for flow in snapshot.flows:
        create = to_create_definition(flow.definition)
        for candidate in (flow.definition, create):
            errors = list(validator.iter_errors(candidate))
            assert not errors, f"{flow.name}: {errors[0].message} at {list(errors[0].path)}"
        assert set(_statuses(create)) == {"draft"}, flow.name


def test_every_flow_has_an_exact_prediction_and_no_email_is_sent() -> None:
    snapshot, rule_list = rules.offline_snapshot()
    result = rules.predict(snapshot, ["a", "b", "c", "d"], T0, rule_list)
    assert result.exact, result.unknown
    assert result.sends == 0
    assert all(len(paths) == 1 for paths in result.sample)  # flow 17: always the same path
    numbers = {f.name[len(rules.PREFIX) :][:2] for f in snapshot.flows}
    assert numbers == {c.flow for c in result.checks} | {"17"}


def test_plan_starts_each_flow_only_through_its_own_case() -> None:
    snapshot, _ = rules.offline_snapshot()
    used = {d.name for d in rules.PLAN if d.kind == "event"}
    wanted = {
        t["trigger_filter"]["condition_groups"][0]["conditions"][0]["filter"]["value"]
        for f in snapshot.flows
        for t in f.definition["triggers"]
        if t["type"] == "metric"
    }
    assert used == wanted

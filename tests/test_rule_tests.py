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


# What Klaviyo did on 2026-12-28 for all three test profiles (docs/VERIFY.md, "Rule test results"),
# not what the simulator said beforehand: it was wrong about 10, 12, 13 and 17. Values that arrived
# a minute or so after the check are listed as the value they settled on. Flow 16's second check
# (the next day) is a prediction.
LIVE: dict[tuple[str, int, str], str | None] = {
    ("01", 3, "wtr_filter_a"): "ran",
    ("01", 14, "wtr_filter_b"): None,
    ("01", 35, "wtr_filter_b"): None,
    ("01", 35, "wtr_filter_c"): "ran",
    ("01", 35, "wtr_filter_d"): "ran",
    ("02", 25, "wtr_gated_split"): "yes",
    ("03", 5, "wtr_message"): "ran",
    ("04", 5, "wtr_branch_specific_first"): "first",
    ("05", 5, "wtr_branch_general_first"): "first",
    ("06", 3, "wtr_list_default"): "in",
    ("06", 9, "wtr_list_default"): "cleared",
    ("06", 25, "wtr_list_default"): "cleared",
    ("07", 3, "wtr_list_allowed"): "in",
    ("07", 9, "wtr_list_allowed"): "cleared",
    ("07", 25, "wtr_list_allowed"): "in",
    ("08", 5, "wtr_missing_not_equals"): "yes",
    ("09", 5, "wtr_missing_not_contains"): "yes",
    ("10", 5, "wtr_missing_is_false"): "yes",
    ("11", 5, "wtr_missing_less_than"): "no",
    ("12", 9, "wtr_trigger_counts"): "no",
    ("13", 9, "wtr_not_in_flow"): "ran",
    ("13", 25, "wtr_not_in_flow"): "ran",
    ("14", 4, "wtr_hourly"): "in",
    ("14", 35, "wtr_hourly"): "cleared",
    ("14", 75, "wtr_hourly"): "in",
    ("15", 19, "wtr_overlap"): "ran",
    ("15", 23, "wtr_overlap"): "cleared",
    ("15", 30, "wtr_overlap"): "ran",
    ("16", 60, "wtr_until"): None,
    ("16", rules.DAY, "wtr_until"): "ran",
    ("18", 5, "wtr_update_seen"): "yes",
}


def test_simulator_reproduces_what_klaviyo_did() -> None:
    snapshot, rule_list = rules.offline_snapshot()
    result = rules.predict(snapshot, [f"p{i}" for i in range(40)], T0, rule_list)
    assert {(c.flow, c.minute, c.key): v for c, v in result.checks.items()} == LIVE
    assert result.sends == 0
    # 17: each run draws again, so about 3 in 4 people take both paths within three runs.
    assert 20 <= sum(len(paths) == 2 for paths in result.sample) <= 38
    # 13: the old "has not been in this flow" filter without re-entry criteria is flagged.
    assert [u.split(" ", 1)[1] for u in result.unknown] == [
        "profile-not-in-flow:flow filter without re-entry criteria"
    ]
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

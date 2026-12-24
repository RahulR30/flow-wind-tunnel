"""End-to-end behaviour on the bundled demo account, plus fixes and analysis units."""

from __future__ import annotations

import copy

import pytest
from conftest import START, M, at, email, metric_flow, snapshot, zero_since_start

from windtunnel.analysis import Policy, _peak_in_window, analyze
from windtunnel.engine import Scenario, SimConfig, TrackEvent, simulate
from windtunnel.fixes import AddMessageCondition, SetMessageField, apply_fixes, to_create_definition
from windtunnel.plan import audit, build_scenarios, compare, plan_fixes
from windtunnel.snapshot import AccountSnapshot
from windtunnel.state import ProfileState

CFG = SimConfig(start=START, days=30)


@pytest.fixture(scope="module")
def demo_audit():  # type: ignore[no-untyped-def]
    from windtunnel.cli import DEMO_SNAPSHOT
    from windtunnel.snapshot import load_snapshot

    snap = load_snapshot(DEMO_SNAPSHOT)
    scenario = build_scenarios(snap, START, 30, 600, [11])[0]
    return snap, scenario, audit(snap, scenario, CFG, Policy())


def test_peak_window() -> None:
    h = 3600
    assert _peak_in_window([0, h, 2 * h, 30 * h], 24 * h) == 3
    assert _peak_in_window([0, 24 * h], 24 * h) == 1
    assert _peak_in_window([], 24 * h) == 0


def test_demo_account_parses_cleanly(demo_snapshot: AccountSnapshot) -> None:
    from windtunnel.model import parse_flow

    for ref in demo_snapshot.flows:
        flow = parse_flow(ref)
        assert flow.parse_warnings == ()
        assert flow.find_cycle() is None
        assert flow.reachable_action_ids() == set(flow.actions)


def test_demo_finds_the_planted_issues(demo_audit) -> None:  # type: ignore[no-untyped-def]
    _, _, result = demo_audit
    rules = {f.rule for f in result.findings}
    assert {"WT002", "WT004", "WT005", "WT102", "WT103"} <= rules
    assert result.result.is_exact
    wt002 = next(f for f in result.findings if f.rule == "WT002")
    assert wt002.flow_ids == ("FlCart03",)


def test_maya_story_is_stable(demo_audit) -> None:  # type: ignore[no-untyped-def]
    _, _, result = demo_audit
    skips = [t.detail for t in result.result.trace_for("maya") if t.kind == "skip-send"]
    assert "Checkout #1 - Complete your order: Smart Sending" in skips


def test_fix_plan_converges_and_improves(demo_audit) -> None:  # type: ignore[no-untyped-def]
    snap, scenario, before = demo_audit
    plan = plan_fixes(snap, scenario, CFG, Policy())
    assert 1 <= len(plan.rounds) <= 3
    after = audit(plan.fixed_snapshot, scenario, CFG, Policy())
    assert after.metrics.post_conversion == []
    assert (
        len(after.metrics.high_intent_suppressions)
        < len(before.metrics.high_intent_suppressions) / 10
    )
    assert after.metrics.pct_over_threshold < before.metrics.pct_over_threshold
    assert not {"WT002", "WT004", "WT005", "WT103"} & {f.rule for f in after.findings}
    # A second planning pass on the fixed account proposes nothing new.
    assert plan_fixes(plan.fixed_snapshot, scenario, CFG, Policy()).rounds == []


def test_compare_uses_common_scenarios(demo_snapshot: AccountSnapshot) -> None:
    scenarios = build_scenarios(demo_snapshot, START, 10, 120, [1, 2])
    c = compare(demo_snapshot, scenarios, SimConfig(start=START, days=10), Policy())
    assert c.before["profiles"].values == c.after["profiles"].values == (121.0, 121.0)


def test_post_conversion_detection() -> None:
    snap = snapshot(
        metric_flow(
            "K",
            "checkout",
            [
                {
                    "id": "d",
                    "type": "time-delay",
                    "links": {"next": "1"},
                    "data": {"unit": "hours", "value": 2},
                },
                email("1"),
            ],
        )
    )
    p = ProfileState(id="p", email="p@example.com", email_consent="subscribed")
    r = simulate(
        snap,
        Scenario(
            [p], [TrackEvent(at(0, 9), "p", M["checkout"]), TrackEvent(at(0, 10), "p", M["order"])]
        ),
        SimConfig(start=START, days=2),
    )
    m = analyze(r, Policy())
    assert len(m.post_conversion) == 1


class TestFixes:
    def test_apply_is_pure_and_idempotent(self) -> None:
        snap = snapshot(metric_flow("A", "cart", [email("1")]))
        original = copy.deepcopy(snap.model_dump())
        op = AddMessageCondition("A", "1", zero_since_start(M["order"]), "r")
        fixed, applied = apply_fixes(snap, [op])
        assert snap.model_dump() == original
        assert len(applied) == 1
        again, applied2 = apply_fixes(fixed, [op])
        assert applied2 == [] and again.model_dump() == fixed.model_dump()

    def test_set_field(self) -> None:
        snap = snapshot(metric_flow("A", "cart", [email("1", transactional=True)]))
        fixed, applied = apply_fixes(snap, [SetMessageField("A", "1", "transactional", False, "r")])
        assert fixed.flows[0].definition["actions"][0]["data"]["message"]["transactional"] is False
        assert applied[0].before["data"]["message"]["transactional"] is True

    def test_unknown_targets_raise(self) -> None:
        snap = snapshot(metric_flow("A", "cart", [email("1")]))
        with pytest.raises(KeyError):
            apply_fixes(snap, [SetMessageField("A", "nope", "transactional", False, "r")])

    def test_create_definition_uses_temporary_ids(self, demo_snapshot: AccountSnapshot) -> None:
        checkout = next(f for f in demo_snapshot.flows if f.id == "FlChkt04")
        out = to_create_definition(checkout.definition)
        ids = {a["temporary_id"] for a in out["actions"]}
        assert all("id" not in a for a in out["actions"])
        assert out["entry_action_id"] in ids
        for a in out["actions"]:
            for target in (a.get("links") or {}).values():
                assert target is None or target in ids
        assert checkout.definition["actions"][0]["id"] == "4001"  # input untouched

    def test_created_copies_cannot_send(self, demo_snapshot: AccountSnapshot) -> None:
        for flow in demo_snapshot.flows:
            out = to_create_definition(flow.definition)
            statuses = [
                a["data"]["status"] for a in out["actions"] if "status" in a.get("data", {})
            ]
            assert statuses and set(statuses) == {"draft"}, flow.name
        live = to_create_definition(demo_snapshot.flows[0].definition, force_draft=False)
        assert "live" in {a["data"].get("status") for a in live["actions"]}


def test_signup_list_falls_back_to_welcome_trigger(demo_snapshot: AccountSnapshot) -> None:
    from windtunnel.population import signup_list_id

    newsletter = signup_list_id(demo_snapshot)
    assert newsletter is not None
    lists = [  # a real account's default list name
        lst.model_copy(update={"name": "Email List"}) if lst.id == newsletter else lst
        for lst in demo_snapshot.lists
    ]
    renamed = demo_snapshot.model_copy(update={"lists": lists})
    assert signup_list_id(renamed) == newsletter  # found through the live list-triggered flow
    drafts = [f.model_copy(update={"status": "draft"}) for f in renamed.flows]
    assert signup_list_id(renamed.model_copy(update={"flows": drafts})) is None

"""End-to-end behaviour on the bundled demo account, plus fixes and analysis units."""

from __future__ import annotations

import copy
from typing import Any

import pytest
from conftest import START, M, at, delay, email, flt, metric_flow, snapshot, zero_since_start

from windtunnel.analysis import Policy, _peak_in_window, analyze, converted_only_actions
from windtunnel.engine import Scenario, SimConfig, TrackEvent, simulate
from windtunnel.fixes import AddMessageCondition, SetMessageField, apply_fixes, to_create_definition
from windtunnel.model import parse_flow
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


def _buyer_split_flow(split_filter: dict[str, Any], *, buyers_on: str = "n") -> AccountSnapshot:
    """checkout: wait 2 h, reminder 1, split; YES -> reminder 2, NO -> thank-you (3)."""
    links = {"next_if_true": "2", "next_if_false": "3"}
    if buyers_on == "y":
        links = {"next_if_true": "3", "next_if_false": "2"}
    split = {
        "id": "s",
        "type": "conditional-split",
        "links": links,
        "data": {"profile_filter": split_filter},
    }
    return snapshot(
        metric_flow(
            "K",
            "checkout",
            [delay("d", "1", 2), email("1", "s"), split, email("2"), email("3", name="Thanks")],
        )
    )


def _some_since_start(metric_id: str) -> dict[str, Any]:
    c = zero_since_start(metric_id)
    c["measurement_filter"] = {"type": "numeric", "operator": "greater-than", "value": 0}
    return c


class TestBuyerBranch:
    """Messages only reachable once the customer has converted are not reminders sent late."""

    def test_no_side_of_zero_orders_split(self) -> None:
        snap = _buyer_split_flow(flt([zero_since_start(M["order"])]))
        flow = parse_flow(snap.flows[0])
        assert converted_only_actions(flow, M["order"]) == {"3"}

    def test_yes_side_of_ordered_split(self) -> None:
        snap = _buyer_split_flow(flt([_some_since_start(M["order"])]), buyers_on="y")
        flow = parse_flow(snap.flows[0])
        assert converted_only_actions(flow, M["order"]) == {"3"}

    def test_and_group_no_side_is_not_only_buyers(self) -> None:
        other = {
            "type": "profile-property",
            "property": "properties['vip']",
            "filter": {"type": "boolean", "operator": "equals", "value": True},
        }
        snap = _buyer_split_flow(flt([zero_since_start(M["order"])], [other]))
        flow = parse_flow(snap.flows[0])
        assert converted_only_actions(flow, M["order"]) == frozenset()

    def test_thank_you_is_neither_counted_nor_given_an_exit(self) -> None:
        snap = _buyer_split_flow(flt([zero_since_start(M["order"])]))
        p = ProfileState(id="p", email="p@example.com", email_consent="subscribed")
        scenario = Scenario(
            [p], [TrackEvent(at(0, 9), "p", M["checkout"]), TrackEvent(at(0, 10), "p", M["order"])]
        )
        cfg = SimConfig(start=START, days=2, smart_sending_hours={"email": 0})
        result = audit(snap, scenario, cfg, Policy())
        sent = [t.detail for t in result.result.trace_for("p") if t.kind == "send"]
        assert sent == ["email: Email 1", "email: Thanks"]
        # Reminder 1 went out after the order; the thank-you is meant for buyers.
        assert [pc.delivery.action_id for pc in result.metrics.post_conversion] == ["1"]
        wt004 = next(f for f in result.findings if f.rule == "WT004")
        assert set(wt004.action_ids) == {"1", "2"}
        assert {fx.action_id for fx in wt004.fixes} == {"1", "2"}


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

    def test_condition_echoed_with_nulls_is_not_added_again(self) -> None:
        echoed = {**zero_since_start(M["order"]), "metric_filters": None}
        snap = snapshot(metric_flow("A", "cart", [email("1", filters=flt([echoed]))]))
        op = AddMessageCondition("A", "1", zero_since_start(M["order"]), "r")
        _, applied = apply_fixes(snap, [op])
        assert applied == []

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


def ab_test_action(status: str = "live") -> dict[str, Any]:
    """An A/B test as GET /api/flows returns it (shape from a live account, docs/VERIFY.md)."""

    def send(aid: str, msg_id: str, name: str) -> dict[str, Any]:
        return {
            "id": aid,
            "type": "send-email",
            "links": {"next": None},
            "data": {
                "status": status,
                "message": {"id": msg_id, "name": name, "smart_sending_enabled": True},
            },
        }

    return {
        "id": "ab",
        "type": "ab-test",
        "links": {"next": None},
        "data": {
            "status": status,
            "experiment_status": "draft",
            "main_action": send("10", "Mmain", "Checkout #1"),
            "current_experiment": {
                "id": "01EXPERIMENT",
                "name": None,
                "variations": [send("11", "Ma", "A"), send("12", "Mb", "B")],
                "allocations": {"11": 0.5, "12": 0.5},
                "started": None,
                "winner_metric": "unique-opens",
            },
            "concluded_experiment_id": None,
            "winning_variation_id": None,
        },
    }


class TestAbTestFixesAndCopies:
    def test_fix_reaches_every_variation(self) -> None:
        snap = snapshot(metric_flow("A", "checkout", [ab_test_action()]))
        fixed, applied = apply_fixes(
            snap,
            [
                SetMessageField("A", "ab", "smart_sending_enabled", False, "r"),
                AddMessageCondition("A", "ab", zero_since_start(M["order"]), "r"),
            ],
        )
        assert len(applied) == 2
        data = fixed.flows[0].definition["actions"][0]["data"]
        holders = [data["main_action"]] + data["current_experiment"]["variations"]
        for h in holders:
            msg = h["data"]["message"]
            assert msg["smart_sending_enabled"] is False
            groups = msg["additional_filters"]["condition_groups"]
            assert groups == [{"conditions": [zero_since_start(M["order"])]}]

    def test_copy_of_a_live_ab_test_cannot_send(self) -> None:
        source: dict[str, Any] = {"actions": [ab_test_action("live")], "entry_action_id": "ab"}
        out = to_create_definition(source)
        data = out["actions"][0]["data"]
        statuses: list[str] = []

        def walk(o: Any) -> None:
            if isinstance(o, dict):
                if "status" in o:
                    statuses.append(o["status"])
                for v in o.values():
                    walk(v)
            elif isinstance(o, list):
                for v in o:
                    walk(v)

        walk(out)
        assert statuses and set(statuses) == {"draft"}
        inner = [data["main_action"], *data["current_experiment"]["variations"]]
        assert all("id" not in a and a["temporary_id"].startswith("wt-") for a in inner)
        assert all("id" not in a["data"]["message"] for a in inner)
        variation_ids = {v["temporary_id"] for v in data["current_experiment"]["variations"]}
        assert set(data["current_experiment"]["allocations"]) == variation_ids
        for gone in ("experiment_status", "concluded_experiment_id", "winning_variation_id"):
            assert gone not in data
        assert "id" not in data["current_experiment"]
        assert source["actions"][0]["data"]["main_action"]["id"] == "10"  # input untouched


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

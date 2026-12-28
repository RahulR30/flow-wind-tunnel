"""A small slice of the stress test (tests/stress.py) for every CI run, and what it found."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from conftest import HOUR, M, at, delay, email, flt, metric_flow, snapshot, zero_since_start
from stress import (
    Mismatch,
    busy_profile,
    check_broken,
    check_replay,
    check_valid,
    long_flow,
    random_case,
)
from test_engine import run
from test_fixture_schema import validator  # noqa: F401 - a pytest fixture
from typer.testing import CliRunner

from windtunnel import engine
from windtunnel.agent import ChangeRejected, WindTunnel
from windtunnel.analysis import requires_zero_since_start
from windtunnel.cli import app
from windtunnel.engine import AddToList, Simulator, TrackEvent, compute_delay, simulate
from windtunnel.fixes import (
    ActionChange,
    AddMessageCondition,
    apply_fixes,
    to_create_definition,
)
from windtunnel.model import parse_flow
from windtunnel.snapshot import AccountSnapshot, SegmentRef, save_snapshot

NY = ZoneInfo("America/New_York")


# -- the stress test itself ---------------------------------------------------------------


@pytest.mark.parametrize("first", range(0, 120, 20))
def test_random_accounts_agree_with_the_independent_checker(first: int) -> None:
    for seed in range(first, first + 20):
        done = check_valid(random_case(seed))
        assert done["accounts"] == 1


@pytest.mark.parametrize("first", range(0, 80, 20))
def test_damaged_accounts_never_crash_the_audit(first: int) -> None:
    for seed in range(first, first + 20):
        check_broken(random_case(seed))


@pytest.mark.parametrize("case", [long_flow(3000), busy_profile(2000)], ids=["long", "busy"])
def test_extreme_accounts(case: Any) -> None:
    check_replay(case, simulate(case.snapshot, case.scenario, case.config))
    if case.snapshot.flows[0].id == "LONG":
        assert parse_flow(case.snapshot.flows[0]).find_cycle() is None


def test_random_accounts_are_valid_klaviyo_definitions(validator: Any) -> None:  # noqa: F811
    """Otherwise the checks above would say little about real accounts."""
    for seed in range(12):
        for flow in random_case(seed).snapshot.flows:
            errors = list(validator.iter_errors(flow.definition))
            assert not errors, f"seed {seed}: {errors[0].message[:300]}"


def _never(*_: Any, **__: Any) -> bool:
    return False


def _always(*_: Any, **__: Any) -> bool:
    return True


def _late_delay(*args: Any, **kwargs: Any) -> int:
    return compute_delay(*args, **kwargs) + 60


@pytest.mark.parametrize(
    ("target", "name", "bug"),
    [
        (Simulator, "_smart_sending_blocks", _never),
        (Simulator, "_smart_sending_blocks", _always),
        (Simulator, "_lacks_consent", _never),
        (Simulator, "_is_live", _always),
        (Simulator, "_reentry_allows", _always),
        (engine, "compute_delay", _late_delay),
        (engine, "_UNGATED_ACTION_TYPES", frozenset({"send-email", "send-sms", "ab-test"})),
    ],
)
def test_the_checker_notices_a_broken_simulator(
    monkeypatch: pytest.MonkeyPatch, target: Any, name: str, bug: Callable[..., Any]
) -> None:
    """A checker that never complains proves nothing, so plant bugs and expect complaints."""
    monkeypatch.setattr(target, name, bug)
    with pytest.raises(Mismatch):
        for seed in range(60):
            case = random_case(seed)
            check_replay(case, simulate(case.snapshot, case.scenario, case.config))


# -- bugs the stress test found -----------------------------------------------------------


def test_fix_is_applied_when_the_condition_is_only_an_alternative() -> None:
    """'A or no order' lets buyers through, so 'no order' still has to be added on its own."""
    no_order, no_cart = zero_since_start(M["order"]), zero_since_start(M["cart"])
    snap = snapshot(metric_flow("F", "checkout", [email("1", filters=flt([no_cart, no_order]))]))
    op = AddMessageCondition("F", "1", no_order, "Skip buyers")
    fixed, applied = apply_fixes(snap, [op])
    assert len(applied) == 1
    message = fixed.flows[0].definition["actions"][0]["data"]["message"]
    assert requires_zero_since_start(message["additional_filters"], M["order"])
    assert apply_fixes(fixed, [op])[1] == []  # and it is not added twice


def test_zero_large_orders_is_not_zero_orders() -> None:
    large = zero_since_start(M["order"])
    large["metric_filters"] = [
        {
            "property": "$value",
            "filter": {"type": "numeric", "operator": "greater-than", "value": 100},
        }
    ]
    assert not requires_zero_since_start(flt([large]), M["order"])


def test_delay_through_a_skipped_hour_keeps_its_time_of_day() -> None:
    # Clocks go forward at 02:00 on Sunday 2027-03-14. Saturday 02:00 + 1 day is that missing
    # hour, but the message goes out on the Friday after, when 02:00 exists again.
    saturday = int(datetime(2027, 3, 13, 2, 0, tzinfo=NY).timestamp())
    resume = compute_delay(saturday, 1, "days", NY, weekdays=["friday"])
    assert datetime.fromtimestamp(resume, NY) == datetime(2027, 3, 19, 2, 0, tzinfo=NY)


def test_one_unreadable_flow_does_not_hide_the_others() -> None:
    good = metric_flow("GOOD", "cart", [email("1")])
    bad = metric_flow("BAD", "cart", [email("1")])
    bad.definition["triggers"] = "banana"
    r = run(snapshot(bad, good), [TrackEvent(at(0, 9), "p", M["cart"])])
    assert [d.source_id for d in r.deliveries] == ["GOOD"]
    assert r.unknown_features == {("flow:BAD", "flow:unreadable"): 1}


@pytest.mark.parametrize(
    "extra", [{"unit": "fortnights"}, {"value": None}, {"delay_until_time": "banana"}]
)
def test_unreadable_step_stops_the_run_and_is_reported(extra: dict[str, Any]) -> None:
    wait = delay("d", "2", 1)
    wait["data"].update(extra)
    snap = snapshot(metric_flow("F", "cart", [email("1", "d"), wait, email("2")]))
    r = run(snap, [TrackEvent(at(0, 9), "p", M["cart"])])
    assert [d.action_id for d in r.deliveries] == ["1"]
    assert r.runs[0].outcome == "stopped-unreadable-step"
    assert not r.is_exact


@pytest.mark.parametrize(
    "condition",
    [
        {
            "type": "profile-property",
            "property": "email",
            "filter": {"type": "string", "operator": "regex", "value": "("},
        },
        {"type": "profile-property", "filter": {"type": "existence", "operator": "is-set"}},
        {"type": "profile-group-membership", "is_member": False, "group_ids": ["GONE"]},
    ],
    ids=["bad-regex", "no-property", "missing-list"],
)
def test_condition_that_cannot_be_evaluated_is_unknown(condition: dict[str, Any]) -> None:
    snap = snapshot(metric_flow("F", "cart", [email("1", filters=flt([condition]))]))
    events = [TrackEvent(at(0, 9), "p", M["cart"])]
    assert len(run(snap, events, unknown_policy="pass").deliveries) == 1
    r = run(snap, events, unknown_policy="fail")
    assert r.deliveries == [] and not r.is_exact


def test_flow_that_re_adds_people_to_its_own_list_ends_and_is_reported() -> None:
    """Used to run forever: joining L1 starts the flow, which leaves and re-joins L1."""

    def update(aid: str, nxt: str | None, add: bool) -> dict[str, Any]:
        data = {"status": "live", "name": aid, "list_id": "L1", "on_execution": add}
        return {"id": aid, "type": "list-update", "links": {"next": nxt}, "data": data}

    flow = metric_flow(
        "F", "cart", [email("1", "2"), update("2", "3", False), update("3", None, True)]
    )
    flow.definition["triggers"] = [{"type": "list", "id": "L1"}]
    flow.definition["reentry_criteria"] = {"unit": "alltime", "duration": 0}
    r = run(snapshot(flow), [AddToList(at(0, 9), "p", "L1")])
    assert ("flow:F", "flow:keeps re-triggering itself") in r.unknown_features
    assert len(r.runs) == 50


@pytest.mark.parametrize("kind", ["metric", "list", "segment"])
def test_trigger_that_is_not_in_the_snapshot_is_reported(kind: str) -> None:
    flow = metric_flow("F", "cart", [email("1")])
    flow.definition["triggers"] = [{"type": kind, "id": "GONE"}]
    unreadable = SegmentRef(id="GONE", name="Unreadable", definition=None)
    r = run(snapshot(flow, segments=[unreadable]), [])
    assert not r.is_exact


def test_a_flow_with_an_unreadable_step_is_never_copied(tmp_path: Path) -> None:
    bad = delay("d", "2", 1)
    bad["data"] = "banana"
    flow = metric_flow("F", "cart", [email("1", "d"), bad, email("2")])
    with pytest.raises(ValueError, match="cannot be copied: action d"):
        to_create_definition(flow.definition)
    before, after = tmp_path / "before.json", tmp_path / "after.json"
    save_snapshot(snapshot(flow), before)
    flow.definition["actions"][0]["data"]["message"]["smart_sending_enabled"] = False
    save_snapshot(snapshot(flow), after)
    for mode in ("draft", "patch"):
        result = CliRunner().invoke(app, ["apply", str(before), str(after), "--mode", mode])
        assert result.exit_code == 2 and "Not writing anything" in result.output


def test_agent_change_with_an_unreadable_action_is_rejected(demo_snapshot: AccountSnapshot) -> None:
    tunnel = WindTunnel.for_snapshot(demo_snapshot, "2027-01-04", days=2, profiles=5, seeds=(1,))
    flow = demo_snapshot.flows[0]
    action = next(a for a in flow.definition["actions"] if a["type"] == "send-email")
    change = ActionChange(flow.id, action["id"], {**action, "data": "banana"})
    with pytest.raises(ChangeRejected, match="unreadable"):
        tunnel.simulate_change([change])


def test_smart_sending_window_is_inclusive() -> None:
    """Pins the edge that the random accounts reach only rarely."""
    flow = metric_flow("F", "cart", [email("1", "d"), delay("d", "2", 16), email("2")])
    r = run(snapshot(flow), [TrackEvent(at(0, 9), "p", M["cart"])])
    assert [d.time for d in r.deliveries] == [at(0, 9)]
    r = run(
        snapshot(flow),
        [TrackEvent(at(0, 9), "p", M["cart"])],
        smart_sending_hours={"email": 16 - 1 / HOUR},
    )
    assert len(r.deliveries) == 2

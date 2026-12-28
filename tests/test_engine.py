from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from conftest import (
    DAY,
    HOUR,
    START,
    M,
    at,
    delay,
    email,
    flt,
    metric_flow,
    snapshot,
    zero_since_start,
)
from hypothesis import given, settings
from hypothesis import strategies as st

from windtunnel.analysis import Policy
from windtunnel.engine import (
    AddToList,
    CampaignSend,
    Scenario,
    SetProperty,
    SimConfig,
    SimulationError,
    SimulationResult,
    Stimulus,
    TrackEvent,
    compute_delay,
    simulate,
)
from windtunnel.rules import static_findings
from windtunnel.snapshot import AccountSnapshot, FlowRef, SegmentRef
from windtunnel.state import ProfileState

NY = ZoneInfo("America/New_York")


def person(pid: str = "p", **kw: object) -> ProfileState:
    kw.setdefault("email_consent", "subscribed")
    return ProfileState(id=pid, email=f"{pid}@example.com", **kw)  # type: ignore[arg-type]


def run(
    snap: AccountSnapshot,
    stimuli: Iterable[Stimulus],
    profiles: list[ProfileState] | None = None,
    **cfg: Any,
) -> SimulationResult:
    return simulate(
        snap,
        Scenario(profiles or [person()], list(stimuli)),
        SimConfig(start=START, days=cfg.pop("days", 7), **cfg),
    )


def kinds(result, pid: str = "p") -> list[tuple[str, str]]:  # type: ignore[no-untyped-def]
    return [(t.kind, t.detail) for t in result.trace_for(pid)]


class TestDelays:
    def test_plain_delay(self) -> None:
        assert compute_delay(START, 2, "hours", NY) == START + 2 * HOUR

    def test_until_time_counts_calendar_days(self) -> None:
        # Klaviyo's help-center example: enter at 4 PM, "wait 1 day until 3 PM" -> 3 PM the
        # next day, 23 hours later (not the day after).
        resume = compute_delay(at(0, 16), 1, "days", NY, until_time="15:00:00")
        assert resume == at(1, 15)
        resume = compute_delay(at(0, 15), 1, "days", NY, until_time="10:00:00")
        assert resume == at(1, 10)
        resume = compute_delay(at(0, 7), 2, "days", NY, until_time="10:00:00")
        assert resume == at(2, 10)

    @pytest.mark.parametrize(("secondary", "exact"), [(0, True), (None, True), (30, False)])
    def test_unused_secondary_value_is_exact(self, secondary: int | None, exact: bool) -> None:
        # A live pull returns secondary_value 0 on hour delays and null on day delays.
        f = metric_flow(
            "K", "checkout", [delay("d", "1", 2, secondary_value=secondary), email("1")]
        )
        r = run(snapshot(f), [TrackEvent(at(0, 9), "p", M["checkout"])])
        assert r.deliveries[0].time == at(0, 11)
        assert r.is_exact is exact

    def test_until_time_zero_days_rolls_to_next_occurrence(self) -> None:
        assert compute_delay(at(0, 15), 0, "days", NY, until_time="10:00") == at(1, 10)
        assert compute_delay(at(0, 7), 0, "days", NY, until_time="10:00") == at(0, 10)

    def test_weekdays_help_center_example(self) -> None:
        # Enter on a Tuesday, wait 2 days, send only Mon/Wed/Fri -> Friday.
        tuesday = at(1, 12)
        assert datetime.fromtimestamp(tuesday, NY).strftime("%a") == "Tue"
        resume = compute_delay(tuesday, 2, "days", NY, weekdays=["monday", "wednesday", "friday"])
        assert datetime.fromtimestamp(resume, NY).strftime("%a %H:%M") == "Fri 12:00"

    def test_until_time_same_day_when_still_ahead(self) -> None:
        resume = compute_delay(at(0, 7), 1, "hours", NY, until_time="10:00")
        assert resume == at(0, 10)

    def test_weekdays(self) -> None:
        # Friday 12:00 + 1 hour, only Mondays allowed -> next Monday 13:00
        resume = compute_delay(at(4, 12), 1, "hours", NY, weekdays=["monday"])
        assert datetime.fromtimestamp(resume, NY).strftime("%a %H:%M") == "Mon 13:00"

    def test_dst_boundary_keeps_wall_clock(self) -> None:
        march = int(datetime(2027, 3, 13, 9, 0, tzinfo=NY).timestamp())  # day before US DST starts
        resume = compute_delay(march, 1, "days", NY, until_time="09:00")
        assert datetime.fromtimestamp(resume, NY).strftime("%d %H:%M") == "14 09:00"

    def test_bad_unit(self) -> None:
        with pytest.raises(SimulationError):
            compute_delay(START, 1, "fortnights", NY)


class TestEntryAndFilters:
    def test_metric_trigger_and_delay(self) -> None:
        snap = snapshot(metric_flow("F", "cart", [delay("1", "2", 4), email("2")]))
        r = run(snap, [TrackEvent(at(0, 9), "p", M["cart"])])
        assert [d.time for d in r.deliveries] == [at(0, 13)]

    def test_trigger_filter_blocks(self) -> None:
        tf = flt(
            [
                {
                    "type": "metric-property",
                    "metric_id": M["cart"],
                    "field": "$value",
                    "filter": {"type": "numeric", "operator": "greater-than", "value": 100},
                }
            ]
        )
        snap = snapshot(metric_flow("F", "cart", [email("1")], trigger_filter=tf))
        r = run(
            snap,
            [
                TrackEvent(at(0, 9), "p", M["cart"], {"$value": 50}),
                TrackEvent(at(1, 9), "p", M["cart"], {"$value": 150}),
            ],
        )
        assert len(r.deliveries) == 1
        assert ("entry-blocked", "trigger filter") in kinds(r)

    def test_event_that_starts_a_flow_is_not_since_starting_it(self) -> None:
        # Klaviyo's own winback recipe: triggered by an order, skipped after the *next* order.
        flow = metric_flow(
            "F",
            "order",
            [delay("1", "2", 24), email("2")],
            profile_filter=flt([zero_since_start(M["order"])]),
        )
        once = [TrackEvent(at(0, 9), "p", M["order"])]
        assert [d.time for d in run(snapshot(flow), once).deliveries] == [at(1, 9)]
        twice = [*once, TrackEvent(at(0, 15), "p", M["order"])]
        assert [d.time for d in run(snapshot(flow), twice).deliveries] == [at(1, 15)]

    def test_flow_filter_rechecked_before_each_action(self) -> None:
        snap = snapshot(
            metric_flow(
                "F",
                "cart",
                [delay("1", "2", 4), email("2")],
                profile_filter=flt([zero_since_start(M["checkout"])]),
            )
        )
        r = run(
            snap, [TrackEvent(at(0, 9), "p", M["cart"]), TrackEvent(at(0, 10), "p", M["checkout"])]
        )
        # Help center: failing the profile filter skips the action; the run is not removed.
        assert r.deliveries == []
        assert r.runs[0].outcome == "completed"
        assert [t.detail for t in r.trace if t.kind == "skip-send"] == ["Email 2: flow filter"]

    @pytest.mark.parametrize(
        ("consent", "status", "transactional", "reason"),
        [
            # Live 2026-12-24: Klaviyo reported "Person Suppressed" for a profile failing both.
            ("suppressed", "live", False, "no marketing consent"),
            ("never_subscribed", "live", False, "flow filter"),
            ("suppressed", "live", True, "flow filter"),  # transactional email needs no consent
            ("suppressed", "draft", False, "flow filter"),
        ],
    )
    def test_reason_when_flow_filter_fails(
        self, consent: str, status: str, transactional: bool, reason: str
    ) -> None:
        action = email("2")
        action["data"]["status"] = status
        action["data"]["message"]["transactional"] = transactional
        snap = snapshot(
            metric_flow(
                "F",
                "cart",
                [delay("1", "2", 4), action],
                profile_filter=flt([zero_since_start(M["checkout"])]),
            )
        )
        r = run(
            snap,
            [TrackEvent(at(0, 9), "p", M["cart"]), TrackEvent(at(0, 10), "p", M["checkout"])],
            profiles=[person(email_consent=consent)],
        )
        assert r.deliveries == []
        assert dict(r.skip_reasons) == {("F", "2", reason): 1}

    def test_profile_filter_is_checked_at_entry(self) -> None:
        # Filter: is a member of list L1. Members get both emails; non-members never enter.
        member = flt([{"type": "profile-group-membership", "is_member": True, "group_ids": ["L1"]}])
        snap = snapshot(
            metric_flow(
                "F",
                "cart",
                [email("1", "d", smart=False), delay("d", "2", 4), email("2", smart=False)],
                profile_filter=None,
            )
        )
        snap.flows[0].definition["profile_filter"] = member
        r = run(
            snap, [TrackEvent(at(0, 9), "p", M["cart"])], profiles=[person(lists={"L1": at(0, 8)})]
        )
        assert len(r.deliveries) == 2  # baseline: member throughout
        r = run(
            snap,
            [TrackEvent(at(0, 9), "p", M["cart"])],
            profiles=[person()],
        )
        assert r.deliveries == []  # never a member: does not even enter

    def test_requalifying_later_receives_later_message(self) -> None:
        # Filter fails at the first email (opted out of marketing via property), passes later.
        opted_in = flt(
            [
                {
                    "type": "profile-property",
                    "property": "properties['vip']",
                    "filter": {"type": "boolean", "operator": "equals", "value": True},
                }
            ]
        )
        snap = snapshot(
            metric_flow(
                "F",
                "cart",
                [
                    delay("d0", "1", 1),
                    email("1", "d", smart=False),
                    delay("d", "2", 4),
                    email("2", smart=False),
                ],
            )
        )
        snap.flows[0].definition["profile_filter"] = opted_in
        r = run(
            snap,
            [
                TrackEvent(at(0, 9), "p", M["cart"]),
                SetProperty(at(0, 9, 30), "p", "vip", False),
                SetProperty(at(0, 12), "p", "vip", True),
            ],
            profiles=[person(properties={"vip": True})],
        )
        assert [d.action_id for d in r.deliveries] == ["2"]
        assert r.runs[0].outcome == "completed"

    def test_reentry_alltime_once(self) -> None:
        snap = snapshot(
            metric_flow(
                "F", "cart", [email("1", smart=False)], reentry={"duration": 1, "unit": "alltime"}
            )
        )
        r = run(snap, [TrackEvent(at(0, 9), "p", M["cart"]), TrackEvent(at(2, 9), "p", M["cart"])])
        assert len(r.deliveries) == 1

    def test_update_profile_is_seen_by_the_next_step(self) -> None:
        # Klaviyo's API only accepts custom properties written as properties['name'] here.
        def update(aid: str, operator: str, nxt: str) -> dict[str, Any]:
            op = {"operator": operator, "property_key": "properties['vip']"}
            if operator == "update":
                op |= {"property_type": "string", "property_value": "yes"}
            data = {"status": "live", "profile_operations": [op]}
            return {"id": aid, "type": "update-profile", "links": {"next": nxt}, "data": data}

        condition = {
            "type": "profile-property",
            "property": "properties['vip']",
            "filter": {"type": "string", "operator": "equals", "value": "yes"},
        }
        for operator, sent in (("update", "3"), ("delete", "4")):
            split = {
                "id": "2",
                "type": "conditional-split",
                "links": {"next_if_true": "3", "next_if_false": "4"},
                "data": {"profile_filter": {"condition_groups": [{"conditions": [condition]}]}},
            }
            flow = metric_flow(
                "F", "cart", [update("1", operator, "2"), split, email("3"), email("4")]
            )
            start = {"vip": "yes"} if operator == "delete" else {}
            r = run(
                snapshot(flow),
                [TrackEvent(at(0, 9), "p", M["cart"])],
                profiles=[person(properties=start)],
            )
            assert [d.action_id for d in r.deliveries] == [sent]

    def test_missing_reentry_uses_klaviyos_default_for_the_trigger(self) -> None:
        # Help center: list and segment flows default to "No re-entry", metric flows to "Allow".
        for criteria, runs in ((None, 1), ({"unit": "alltime", "duration": 0}, 2)):
            flow = metric_flow(
                "F",
                "cart",
                [
                    {
                        "id": "1",
                        "type": "list-update",
                        "links": {"next": None},
                        "data": {
                            "name": "leave",
                            "on_execution": False,
                            "list_id": "L1",
                            "status": "live",
                        },
                    }
                ],
                reentry=criteria,
            )
            flow.definition["triggers"] = [{"type": "list", "id": "L1"}]
            r = run(
                snapshot(flow), [AddToList(at(0, 9), "p", "L1"), AddToList(at(0, 12), "p", "L1")]
            )
            assert len(r.runs) == runs, criteria
        metric = metric_flow("F", "cart", [email("1", smart=False)])
        assert (
            len(run(snapshot(metric), [TrackEvent(at(0, h), "p", M["cart"]) for h in (9, 12)]).runs)
            == 2
        )

    def test_reentry_window(self) -> None:
        snap = snapshot(
            metric_flow(
                "F", "cart", [email("1", smart=False)], reentry={"duration": 1, "unit": "day"}
            )
        )
        r = run(
            snap,
            [
                TrackEvent(at(0, 9), "p", M["cart"]),
                TrackEvent(at(0, 15), "p", M["cart"]),
                TrackEvent(at(1, 10), "p", M["cart"]),
            ],
        )
        assert len(r.deliveries) == 2

    def test_unsupported_trigger_makes_result_inexact(self) -> None:
        f = FlowRef(
            id="P",
            name="Price drop",
            status="live",
            definition={
                "triggers": [{"type": "price-drop"}],
                "actions": [email("1")],
                "entry_action_id": "1",
            },
        )
        r = run(snapshot(f), [])
        assert not r.is_exact
        assert ("flow:P", "trigger:price-drop") in r.unknown_features

    @pytest.mark.parametrize(("add", "sent"), [(True, 1), (False, 0)])
    def test_list_update_action_can_trigger_list_flows(self, add: bool, sent: int) -> None:
        adder = metric_flow(
            "A",
            "cart",
            [
                {
                    "id": "9",
                    "type": "list-update",
                    "links": {"next": None},
                    "data": {"name": "x", "list_id": "L1", "on_execution": add, "status": "live"},
                }
            ],
        )
        listener = FlowRef(
            id="W",
            name="W",
            status="live",
            definition={
                "triggers": [{"type": "list", "id": "L1"}],
                "actions": [email("1")],
                "entry_action_id": "1",
            },
        )
        r = run(snapshot(adder, listener), [TrackEvent(at(0, 9), "p", M["cart"])])
        assert len(r.deliveries) == sent
        assert r.is_exact
        assert ("L1" in r.profiles["p"].lists) is add

    def test_list_trigger_fires_once_per_membership(self) -> None:
        f = FlowRef(
            id="W",
            name="W",
            status="live",
            definition={
                "triggers": [{"type": "list", "id": "L1"}],
                "actions": [email("1", smart=False)],
                "entry_action_id": "1",
            },
        )
        r = run(snapshot(f), [AddToList(at(0, 9), "p", "L1"), AddToList(at(1, 9), "p", "L1")])
        assert len(r.deliveries) == 1

    def test_segment_trigger_on_join_only(self) -> None:
        seg = SegmentRef(
            id="S",
            name="3+ orders",
            definition=flt(
                [
                    {
                        "type": "profile-metric",
                        "metric_id": M["order"],
                        "measurement": "count",
                        "measurement_filter": {
                            "type": "numeric",
                            "operator": "greater-than-or-equal",
                            "value": 3,
                        },
                        "timeframe_filter": {"type": "date", "operator": "alltime"},
                    }
                ]
            ),
        )
        f = FlowRef(
            id="V",
            name="VIP",
            status="live",
            definition={
                "triggers": [{"type": "segment", "id": "S"}],
                "actions": [email("1")],
                "entry_action_id": "1",
            },
        )
        events = [TrackEvent(at(d, 9), "p", M["order"]) for d in range(5)]
        r = run(snapshot(f, segments=[seg]), events)
        assert len(r.deliveries) == 1
        assert r.deliveries[0].time == at(2, 9)

    def test_date_trigger_birthday(self) -> None:
        f = FlowRef(
            id="B",
            name="Bday",
            status="live",
            definition={
                "triggers": [
                    {
                        "type": "date",
                        "date_field_type": "profile-property",
                        "date_profile_property": "properties['birthday']",
                        "timedelta_unit_before_date": "days",
                        "timedelta_value_before_date": 0,
                        "recurrence_frequency": "annually",
                    }
                ],
                "actions": [email("1")],
                "entry_action_id": "1",
            },
        )
        r = run(snapshot(f), [], profiles=[person(properties={"birthday": "1995-01-07"})])
        assert [
            datetime.fromtimestamp(d.time, NY).strftime("%b %d %H:%M") for d in r.deliveries
        ] == ["Jan 07 00:00"]

    @pytest.mark.parametrize(
        ("tz", "expected_utc_hour"), [("profile", 14), ("America/Los_Angeles", 17)]
    )
    def test_date_trigger_time_and_timezone(self, tz: str, expected_utc_hour: int) -> None:
        f = FlowRef(
            id="B",
            name="Bday",
            status="live",
            definition={
                "triggers": [
                    {
                        "type": "date",
                        "date_field_type": "profile-property",
                        "date_profile_property": "properties['birthday']",
                        "timedelta_unit_before_date": "days",
                        "timedelta_value_before_date": 3,
                        "recurrence_frequency": "annually",
                        "timezone": tz,
                        "trigger_time": "09:00:00",
                    }
                ],
                "actions": [email("1")],
                "entry_action_id": "1",
            },
        )
        r = run(snapshot(f), [], profiles=[person(properties={"birthday": "1995-01-10"})])
        (d,) = r.deliveries
        when = datetime.fromtimestamp(d.time, ZoneInfo("UTC"))
        assert (when.day, when.hour) == (7, expected_utc_hour)  # 3 days before, 09:00 local

    def test_date_trigger_reschedules_on_change(self) -> None:
        f = FlowRef(
            id="B",
            name="Bday",
            status="live",
            definition={
                "triggers": [
                    {
                        "type": "date",
                        "date_field_type": "profile-property",
                        "date_profile_property": "properties['birthday']",
                        "timedelta_unit_before_date": "days",
                        "timedelta_value_before_date": 0,
                        "recurrence_frequency": "annually",
                    }
                ],
                "actions": [email("1")],
                "entry_action_id": "1",
            },
        )
        r = run(
            snapshot(f),
            [SetProperty(at(0, 8), "p", "birthday", "1995-01-09")],
            profiles=[person(properties={"birthday": "1995-01-07"})],
            days=10,
        )
        assert [datetime.fromtimestamp(d.time, NY).day for d in r.deliveries] == [9]

    @staticmethod
    def _date_flow(offset: int, unit: str, actions: list[dict[str, Any]], entry: str) -> FlowRef:
        days = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
        return FlowRef(
            id="B",
            name="Bday",
            status="live",
            definition={
                "triggers": [
                    {
                        "type": "date",
                        "date_field_type": "profile-property",
                        "date_profile_property": "properties['birthday']",
                        "timedelta_unit_before_date": unit,
                        "timedelta_value_before_date": offset,
                        "recurrence_frequency": "annually",
                        "timezone": "profile",
                        "trigger_time": "09:00:00",
                        "trigger_days": days,  # what Klaviyo returns when none were chosen
                    }
                ],
                "actions": actions,
                "entry_action_id": entry,
            },
        )

    @staticmethod
    def _target(aid: str, nxt: str | None, time: str) -> dict[str, Any]:
        days = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
        return {
            "id": aid,
            "type": "target-date",
            "links": {"next": nxt},
            "data": {"timezone": "profile", "target_time": time, "target_days": days},
        }

    def test_target_date_on_the_day_is_exact(self) -> None:
        # The shape a live pull returned for a flow that starts on the date (2026-12-24).
        f = self._date_flow(0, "days", [self._target("t", "1", "09:00:00"), email("1")], "t")
        r = run(snapshot(f), [], profiles=[person(properties={"birthday": "1995-01-07"})])
        assert [
            datetime.fromtimestamp(d.time, NY).strftime("%b %d %H:%M") for d in r.deliveries
        ] == ["Jan 07 09:00"]
        assert r.is_exact, r.unknown_features

    def test_target_date_waits_for_the_date(self) -> None:
        actions = [email("1", "t"), self._target("t", "2", "10:00:00"), email("2", smart=False)]
        f = self._date_flow(3, "days", actions, "1")
        r = run(snapshot(f), [], profiles=[person(properties={"birthday": "1995-01-10"})])
        assert [
            datetime.fromtimestamp(d.time, NY).strftime("%b %d %H:%M") for d in r.deliveries
        ] == ["Jan 07 09:00", "Jan 10 10:00"]
        assert r.is_exact, r.unknown_features

    def test_target_date_month_offset_keeps_day_of_month(self) -> None:
        # Entry is clamped to the 28th (Feb 28 for a Mar 31 date); the anchor is still Mar 31.
        actions = [email("1", "t"), self._target("t", "2", "09:00:00"), email("2", smart=False)]
        f = self._date_flow(1, "months", actions, "1")
        r = run(
            snapshot(f),
            [],
            profiles=[person(properties={"birthday": "1995-03-31"})],
            days=90,
        )
        assert [datetime.fromtimestamp(d.time, NY).strftime("%b %d") for d in r.deliveries] == [
            "Feb 28",
            "Mar 31",
        ]

    def test_target_date_outside_a_date_flow_is_unknown(self) -> None:
        f = metric_flow("K", "checkout", [self._target("t", "1", "09:00:00"), email("1")])
        r = run(snapshot(f), [TrackEvent(at(0, 9), "p", M["checkout"])])
        assert not r.is_exact


class TestSending:
    def test_transactional_sms_still_needs_consent(self) -> None:
        sms = {
            "id": "1",
            "type": "send-sms",
            "links": {"next": None},
            "data": {"status": "live", "message": {"body": "x", "transactional": True}},
        }
        snap = snapshot(metric_flow("A", "order", [sms]))
        no_sms = person(phone_number="+16175550100")  # email subscribed, SMS never subscribed
        r = run(snap, [TrackEvent(at(0, 9), "p", M["order"])], profiles=[no_sms])
        assert r.deliveries == []
        unsubscribed = ProfileState(id="p", email="p@example.com", email_consent="unsubscribed")
        snap = snapshot(metric_flow("A", "order", [email("1", transactional=True)]))
        r = run(snap, [TrackEvent(at(0, 9), "p", M["order"])], profiles=[unsubscribed])
        assert len(r.deliveries) == 1  # transactional email does not need marketing consent

    def test_sms_windows_by_source(self) -> None:
        sms = {
            "id": "1",
            "type": "send-sms",
            "links": {"next": None},
            "data": {"status": "live", "message": {"body": "x", "smart_sending_enabled": True}},
        }
        snap = snapshot(metric_flow("A", "cart", [sms]))
        texter = person(
            phone_number="+16175550100", sms_consent="subscribed", lists={"L1": at(0, 0)}
        )
        stimuli: list[Stimulus] = [
            CampaignSend(at(0, 8), "C", "Promo", "sms", ("L1",)),
            TrackEvent(at(0, 12), "p", M["cart"]),
        ]
        r = run(
            snap, stimuli, profiles=[texter], smart_sending_hours={"sms": 24, "sms:campaign": 2}
        )
        assert [d.source for d in r.deliveries] == ["campaign", "flow"]  # 4h after a campaign SMS
        r = run(snap, stimuli, profiles=[texter], smart_sending_hours={"sms": 24})
        assert [d.source for d in r.deliveries] == ["campaign"]

    def test_smart_sending_window(self) -> None:
        snap = snapshot(
            metric_flow("A", "viewed", [email("1")]), metric_flow("B", "cart", [email("2")])
        )
        r = run(
            snap,
            [
                TrackEvent(at(0, 9), "p", M["viewed"]),
                TrackEvent(at(0, 20), "p", M["cart"]),
                TrackEvent(at(1, 2), "p", M["cart"]),
            ],
        )
        # 09:00 sent; 20:00 within 16h -> skipped; next day 02:00 is 17h later -> sent
        assert [d.time for d in r.deliveries] == [at(0, 9), at(1, 2)]
        assert r.skip_reasons[("B", "2", "Smart Sending")] == 1

    def test_smart_sending_off_and_transactional(self) -> None:
        snap = snapshot(
            metric_flow("A", "viewed", [email("1")]),
            metric_flow("B", "cart", [email("2", smart=False)]),
            metric_flow("C", "checkout", [email("3", transactional=True)]),
        )
        r = run(
            snap,
            [
                TrackEvent(at(0, 9), "p", M["viewed"]),
                TrackEvent(at(0, 10), "p", M["cart"]),
                TrackEvent(at(0, 11), "p", M["checkout"]),
            ],
        )
        assert len(r.deliveries) == 3

    def test_consent_respected_unless_transactional(self) -> None:
        snap = snapshot(
            metric_flow("A", "viewed", [email("1")]),
            metric_flow("C", "checkout", [email("3", transactional=True)]),
        )
        p = ProfileState(id="p", email="p@example.com", email_consent="unsubscribed")
        r = run(
            snap,
            [TrackEvent(at(0, 9), "p", M["viewed"]), TrackEvent(at(0, 10), "p", M["checkout"])],
            profiles=[p],
        )
        assert [d.source_id for d in r.deliveries] == ["C"]

    def test_draft_message_not_sent_unless_overridden(self) -> None:
        snap = snapshot(metric_flow("A", "cart", [email("1", status="draft")]))
        assert run(snap, [TrackEvent(at(0, 9), "p", M["cart"])]).deliveries == []
        assert (
            len(
                run(
                    snap, [TrackEvent(at(0, 9), "p", M["cart"])], treat_all_actions_as_live=True
                ).deliveries
            )
            == 1
        )

    def test_draft_flow_excluded_by_default(self) -> None:
        snap = snapshot(metric_flow("A", "cart", [email("1")], status="draft"))
        assert run(snap, [TrackEvent(at(0, 9), "p", M["cart"])]).deliveries == []
        assert (
            len(
                run(
                    snap,
                    [TrackEvent(at(0, 9), "p", M["cart"])],
                    include_flow_statuses=("live", "draft"),
                ).deliveries
            )
            == 1
        )

    def test_conditional_split(self) -> None:
        split = {
            "id": "s",
            "type": "conditional-split",
            "links": {"next_if_true": "y", "next_if_false": "n"},
            "data": {
                "profile_filter": flt(
                    [
                        {
                            "type": "profile-property",
                            "property": "properties['vip']",
                            "filter": {"type": "boolean", "operator": "equals", "value": True},
                        }
                    ]
                )
            },
        }
        snap = snapshot(
            metric_flow("A", "cart", [split, email("y", name="yes"), email("n", name="no")])
        )
        r = run(
            snap,
            [TrackEvent(at(0, 9), "p", M["cart"]), TrackEvent(at(0, 9), "q", M["cart"])],
            profiles=[person(properties={"vip": True}), person("q")],
        )
        assert sorted(d.label for d in r.deliveries) == ["no", "yes"]

    def test_campaign_uses_smart_sending(self) -> None:
        snap = snapshot(metric_flow("A", "cart", [email("1")]))
        r = run(
            snap,
            [
                AddToList(at(0, 8), "p", "L1"),
                TrackEvent(at(0, 9), "p", M["cart"]),
                CampaignSend(at(0, 12), "C1", "Sale", "email", ("L1",)),
            ],
        )
        assert [d.source for d in r.deliveries] == ["flow"]


class TestHonestyAndSafety:
    def test_unknown_policy_gives_bounds(self) -> None:
        unknown = flt([{"type": "profile-predictive-analytics", "dimension": "churn"}])
        snap = snapshot(metric_flow("A", "cart", [email("1")], profile_filter=unknown))
        stim = [TrackEvent(at(0, 9), "p", M["cart"])]
        upper = run(snap, stim, unknown_policy="pass")
        lower = run(snap, stim, unknown_policy="fail")
        assert len(upper.deliveries) == 1 and len(lower.deliveries) == 0
        assert not upper.is_exact
        assert ("flow:A", "condition:profile-predictive-analytics") in upper.unknown_features

    def test_unsupported_action_passes_through_and_is_counted(self) -> None:
        code = {"id": "c", "type": "code", "links": {"next": "1"}, "data": {}}
        snap = snapshot(metric_flow("A", "cart", [code, email("1")]))
        r = run(snap, [TrackEvent(at(0, 9), "p", M["cart"])])
        assert len(r.deliveries) == 1
        assert r.unknown_features[("flow:A", "action:code")] == 1

    def test_cycle_is_reported_and_does_not_stop_the_audit(self) -> None:
        loop = metric_flow("A", "cart", [email("0", "1"), delay("1", "2", 1), delay("2", "1", 1)])
        snap = snapshot(loop, metric_flow("B", "cart", [email("1")]))
        r = run(snap, [TrackEvent(at(0, 9), "p", M["cart"])], days=120)
        assert [d.source_id for d in r.deliveries] == ["B"]
        assert not r.is_exact
        findings = static_findings(r, Policy())
        assert any(f.rule == "WT001" and "Cycle" in f.detail for f in findings)

    def test_step_limit(self) -> None:
        snap = snapshot(metric_flow("A", "cart", [email("1", "2"), email("2", "3"), email("3")]))
        with pytest.raises(SimulationError, match="max steps"):
            run(snap, [TrackEvent(at(0, 9), "p", M["cart"])], max_steps_per_run=2)

    def test_scenario_is_not_mutated(self) -> None:
        snap = snapshot(metric_flow("A", "cart", [email("1")]))
        p = person()
        sc = Scenario([p], [TrackEvent(at(0, 9), "p", M["cart"])])
        simulate(snap, sc, SimConfig(start=START, days=2))
        assert p.events == [] and p.deliveries == []

    def test_unknown_profile_is_an_error(self) -> None:
        snap = snapshot(metric_flow("A", "cart", [email("1")]))
        with pytest.raises(SimulationError):
            run(snap, [TrackEvent(at(0, 9), "ghost", M["cart"])])


@settings(max_examples=15, deadline=None)
@given(seed=st.integers(min_value=0, max_value=10_000))
def test_determinism(
    seed: int,
) -> None:
    from windtunnel.cli import DEMO_SNAPSHOT
    from windtunnel.population import PopulationConfig, generate_population
    from windtunnel.snapshot import load_snapshot

    snap = load_snapshot(DEMO_SNAPSHOT)
    sc = generate_population(snap, START, 10, PopulationConfig(size=40, seed=seed))
    a = simulate(snap, sc, SimConfig(start=START, days=10))
    b = simulate(snap, sc, SimConfig(start=START, days=10))
    assert a.trace == b.trace
    assert a.deliveries == b.deliveries
    # Invariants: nothing is delivered outside the window, and nothing violates consent.
    for d in a.deliveries:
        assert START <= d.time < START + 10 * DAY
        if not d.transactional:
            assert a.profiles[d.profile_id].can_receive_marketing(d.channel)

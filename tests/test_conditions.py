from __future__ import annotations

from typing import Any

import pytest
from conftest import DAY, HOUR, START, M, zero_since_start

from windtunnel.conditions import EvalContext, Tri, all_of, any_of, eval_filter, eval_value_filter
from windtunnel.state import Delivery, Event, ProfileState


def ctx(profile: ProfileState | None = None, now: int = START + 10 * DAY, **kw: Any) -> EvalContext:
    return EvalContext(
        profile=profile or ProfileState(id="p", email="p@example.com"), now=now, **kw
    )


def prop(name: str, op: str, value: Any, ftype: str = "string") -> dict[str, Any]:
    return {
        "type": "profile-property",
        "property": f"properties['{name}']",
        "filter": {"type": ftype, "operator": op, "value": value},
    }


UNKNOWN_COND = {"type": "profile-predictive-analytics", "dimension": "churn"}


class TestLogic:
    def test_three_valued_or_and(self) -> None:
        assert any_of([Tri.FALSE, Tri.UNKNOWN]) is Tri.UNKNOWN
        assert any_of([Tri.UNKNOWN, Tri.TRUE]) is Tri.TRUE
        assert all_of([Tri.TRUE, Tri.UNKNOWN]) is Tri.UNKNOWN
        assert all_of([Tri.UNKNOWN, Tri.FALSE]) is Tri.FALSE

    def test_groups_are_and_conditions_within_group_are_or(self) -> None:
        # Spec (2026-10-15): "Condition groups are combined with AND"; "Conditions within a
        # group are combined with OR".
        p = ProfileState(id="p", properties={"tier": "gold", "city": "Boston"})
        same_group = {
            "condition_groups": [
                {"conditions": [prop("tier", "equals", "silver"), prop("city", "equals", "Boston")]}
            ]
        }
        two_groups = {
            "condition_groups": [
                {"conditions": [prop("tier", "equals", "silver")]},
                {"conditions": [prop("city", "equals", "Boston")]},
            ]
        }
        assert eval_filter(same_group, ctx(p)) is Tri.TRUE
        assert eval_filter(two_groups, ctx(p)) is Tri.FALSE

    def test_empty_filter_matches(self) -> None:
        assert eval_filter(None, ctx()) is Tri.TRUE
        assert eval_filter({"condition_groups": []}, ctx()) is Tri.TRUE

    def test_unknown_condition_is_reported_not_guessed(self) -> None:
        c = ctx()
        assert eval_filter({"condition_groups": [{"conditions": [UNKNOWN_COND]}]}, c) is Tri.UNKNOWN
        assert c.unknown_features == {"condition:profile-predictive-analytics"}


class TestValueFilters:
    @pytest.mark.parametrize(
        ("op", "value", "target", "expected"),
        [
            ("equals", "a", "a", True),
            ("not-equals", "a", "a", False),
            ("contains", "abc", "b", True),
            ("starts-with", "abc", "a", True),
            ("ends-with", "abc", "c", True),
            ("regex", "abc", "^a.c$", True),
            ("not-contains", None, "x", True),
            ("equals", None, "x", False),
        ],
    )
    def test_string(self, op: str, value: Any, target: Any, expected: bool) -> None:
        assert eval_value_filter(
            {"type": "string", "operator": op, "value": target}, value, ctx()
        ) is Tri.of(expected)

    @pytest.mark.parametrize(
        ("op", "value", "target", "expected"),
        [
            ("greater-than", 5, 3, True),
            ("less-than-or-equal", 3, 3, True),
            ("equals", "4", 4, True),
            ("greater-than", None, 0, False),
        ],
    )
    def test_numeric(self, op: str, value: Any, target: Any, expected: bool) -> None:
        assert eval_value_filter(
            {"type": "numeric", "operator": op, "value": target}, value, ctx()
        ) is Tri.of(expected)

    def test_relative_dates(self) -> None:
        c = ctx(now=START + 10 * DAY)
        recent = START + 9 * DAY
        old = START
        last3 = {"type": "date", "operator": "in-the-last", "unit": "day", "quantity": 3}
        atleast5 = {"type": "date", "operator": "at-least", "unit": "day", "quantity": 5}
        assert eval_value_filter(last3, recent, c) is Tri.TRUE
        assert eval_value_filter(last3, old, c) is Tri.FALSE
        assert eval_value_filter(atleast5, old, c) is Tri.TRUE
        assert eval_value_filter(last3, "2027-01-13T00:00:00Z", c) is Tri.TRUE

    def test_existence_and_boolean(self) -> None:
        assert (
            eval_value_filter({"type": "existence", "operator": "is-set"}, "", ctx()) is Tri.FALSE
        )
        assert (
            eval_value_filter({"type": "boolean", "operator": "equals", "value": True}, True, ctx())
            is Tri.TRUE
        )


class TestProfileConditions:
    def test_metric_count_since_flow_start(self) -> None:
        p = ProfileState(id="p")
        p.add_event(Event(START + HOUR, M["order"]))  # before the run started
        c = ctx(p, now=START + 5 * HOUR, run_entered_at=START + 2 * HOUR)
        assert (
            eval_filter({"condition_groups": [{"conditions": [zero_since_start(M["order"])]}]}, c)
            is Tri.TRUE
        )
        p.add_event(Event(START + 3 * HOUR, M["order"]))
        assert (
            eval_filter({"condition_groups": [{"conditions": [zero_since_start(M["order"])]}]}, c)
            is Tri.FALSE
        )

    def test_flow_start_without_run_is_unknown(self) -> None:
        c = ctx()
        assert (
            eval_filter({"condition_groups": [{"conditions": [zero_since_start(M["order"])]}]}, c)
            is Tri.UNKNOWN
        )

    def test_metric_sum_with_property_filter(self) -> None:
        p = ProfileState(id="p")
        p.add_event(Event(START, M["order"], {"$value": 120.0, "Brand": "A"}))
        p.add_event(Event(START + 1, M["order"], {"$value": 80.0, "Brand": "B"}))
        cond = {
            "type": "profile-metric",
            "metric_id": M["order"],
            "measurement": "sum",
            "measurement_filter": {"type": "numeric", "operator": "greater-than", "value": 100},
            "timeframe_filter": {"type": "date", "operator": "alltime"},
            "metric_filters": [
                {
                    "property": "Brand",
                    "filter": {"type": "string", "operator": "equals", "value": "B"},
                }
            ],
        }
        assert eval_filter({"condition_groups": [{"conditions": [cond]}]}, ctx(p)) is Tri.FALSE

    @pytest.mark.parametrize(
        ("status", "can_receive"),
        [
            ("subscribed", True),
            ("never_subscribed", True),
            ("unsubscribed", False),
            ("suppressed", False),
        ],
    )
    def test_email_consent_matches_schema(self, status: str, can_receive: bool) -> None:
        p = ProfileState(id="p", email="p@example.com", email_consent=status)  # type: ignore[arg-type]
        cond = {
            "type": "profile-marketing-consent",
            "consent": {
                "channel": "email",
                "can_receive_marketing": True,
                "consent_status": {"subscription": "any"},
            },
        }
        assert eval_filter({"condition_groups": [{"conditions": [cond]}]}, ctx(p)) is Tri.of(
            can_receive
        )

    def test_not_in_flow_ignores_the_current_run(self) -> None:
        p = ProfileState(id="p", flow_entries={"F": [START + DAY]})
        cond = {
            "type": "profile-not-in-flow",
            "timeframe_filter": {
                "type": "date",
                "operator": "in-the-last",
                "unit": "day",
                "quantity": 30,
            },
        }
        flt = {"condition_groups": [{"conditions": [cond]}]}
        assert eval_filter(flt, ctx(p, flow_id="F", run_entered_at=START + DAY)) is Tri.TRUE
        assert eval_filter(flt, ctx(p, flow_id="F", run_entered_at=START + 2 * DAY)) is Tri.FALSE

    def test_not_in_flow_as_the_flow_filter_gives_way_to_reentry_criteria(self) -> None:
        cond = {
            "type": "profile-not-in-flow",
            "timeframe_filter": {
                "type": "date",
                "operator": "in-the-last",
                "unit": "day",
                "quantity": 30,
            },
        }
        flt = {"condition_groups": [{"conditions": [cond]}]}
        again = ProfileState(id="p", flow_entries={"F": [START]})
        now: dict[str, Any] = {"flow_id": "F", "run_entered_at": START + DAY}
        stated = ctx(again, **now, flow_states_reentry=True)
        missing = ctx(again, **now, flow_states_reentry=False)
        first_time = ctx(ProfileState(id="p"), **now, flow_states_reentry=False)
        assert eval_filter(flt, stated) is Tri.TRUE
        assert eval_filter(flt, missing) is Tri.UNKNOWN
        assert missing.unknown_features == {
            "profile-not-in-flow:flow filter without re-entry criteria"
        }
        assert eval_filter(flt, first_time) is Tri.TRUE and not first_time.unknown_features

    @pytest.mark.parametrize(
        ("condition", "in_flow"),
        [
            (prop("x", "not-equals", "red"), Tri.TRUE),
            (prop("x", "not-contains", "red"), Tri.TRUE),
            (prop("x", "equals", False, "boolean"), Tri.TRUE),
            (prop("x", "equals", True, "boolean"), Tri.FALSE),
            (prop("x", "less-than", 5, "numeric"), Tri.FALSE),
        ],
    )
    def test_missing_property_in_flows_and_segments(
        self, condition: dict[str, Any], in_flow: Tri
    ) -> None:
        # Flows: live, VERIFY.md rule tests 08 to 11. Segments leave them out: help center.
        flt = {"condition_groups": [{"conditions": [condition]}]}
        assert eval_filter(flt, ctx()) is in_flow
        assert eval_filter(flt, ctx(in_segment=True)) is Tri.FALSE

    def test_segment_can_still_ask_for_missing_and_keeps_false_and_zero(self) -> None:
        not_set = {**prop("x", "", None), "filter": {"type": "existence", "operator": "not-set"}}
        groups = {"condition_groups": [{"conditions": [not_set]}]}
        assert eval_filter(groups, ctx(in_segment=True)) is Tri.TRUE
        for value in (False, 0):
            p = ProfileState(id="p", properties={"x": value})
            is_false = {
                "condition_groups": [{"conditions": [prop("x", "equals", False, "boolean")]}]
            }
            assert eval_filter(is_false, ctx(p, in_segment=True)) is Tri.TRUE

    @pytest.mark.parametrize(
        ("value", "is_true", "is_false"),
        [
            (True, Tri.TRUE, Tri.FALSE),
            ("Yes", Tri.TRUE, Tri.FALSE),
            (1, Tri.TRUE, Tri.FALSE),
            ("f", Tri.FALSE, Tri.TRUE),
            (0, Tri.FALSE, Tri.TRUE),
            ("maybe", Tri.FALSE, Tri.FALSE),
            (2, Tri.FALSE, Tri.FALSE),
        ],
    )
    def test_boolean_words(self, value: Any, is_true: Tri, is_false: Tri) -> None:
        p = ProfileState(id="p", properties={"x": value})
        for wanted, verdict in ((True, is_true), (False, is_false)):
            flt = {"condition_groups": [{"conditions": [prop("x", "equals", wanted, "boolean")]}]}
            assert eval_filter(flt, ctx(p)) is verdict

    def test_not_sent_email(self) -> None:
        p = ProfileState(id="p")
        p.deliveries.append(Delivery(START + 9 * DAY, "p", "email", "flow", "F", "1", "x"))
        cond = {
            "type": "profile-not-sent-email",
            "timeframe_filter": {
                "type": "date",
                "operator": "in-the-last",
                "unit": "day",
                "quantity": 2,
            },
        }
        assert eval_filter({"condition_groups": [{"conditions": [cond]}]}, ctx(p)) is Tri.FALSE

    def test_metric_property_on_trigger_event(self) -> None:
        e = Event(START, M["cart"], {"$value": 250})
        cond = {
            "type": "metric-property",
            "metric_id": M["cart"],
            "field": "$value",
            "filter": {"type": "numeric", "operator": "greater-than", "value": 100},
        }
        assert (
            eval_filter({"condition_groups": [{"conditions": [cond]}]}, ctx(trigger_event=e))
            is Tri.TRUE
        )

    def test_sampling_is_deterministic(self) -> None:
        cond = {"type": "profile-sample", "percentage": 50}
        results = [
            eval_filter(
                {"condition_groups": [{"conditions": [cond]}]},
                ctx(ProfileState(id=f"p{i}"), flow_id="F"),
            )
            for i in range(400)
        ]
        again = [
            eval_filter(
                {"condition_groups": [{"conditions": [cond]}]},
                ctx(ProfileState(id=f"p{i}"), flow_id="F"),
            )
            for i in range(400)
        ]
        assert results == again
        share = sum(r is Tri.TRUE for r in results) / len(results)
        assert 0.4 < share < 0.6

    def test_sample_is_drawn_again_for_each_run_and_path(self) -> None:
        flt = {"condition_groups": [{"conditions": [{"type": "profile-sample", "percentage": 50}]}]}

        def draws(**kw: Any) -> list[bool]:
            people = (ProfileState(id=f"p{i}") for i in range(1000))
            return [eval_filter(flt, ctx(p, flow_id="F", **kw)) is Tri.TRUE for p in people]

        first = draws(run_entered_at=START, sample_key="s:a")
        for other in (
            draws(run_entered_at=START + 60, sample_key="s:a"),  # the next run
            draws(run_entered_at=START, sample_key="s:b"),  # the next path of the same split
        ):
            both = sum(a and b for a, b in zip(first, other, strict=True))
            assert 200 < both < 300  # independent: about a quarter pass both

"""Table-driven coverage of every filter operator and condition type the evaluator models.

Shapes follow the Klaviyo 2026-10-15 OpenAPI schemas (StaticDateFilter, RelativeDateRangeFilter,
etc.). Operators the evaluator does not model must come back UNKNOWN and be reported, never
silently guessed.
"""

from __future__ import annotations

from typing import Any

import pytest
from conftest import DAY, HOUR, START, M

from windtunnel.conditions import (
    EvalContext,
    Tri,
    eval_condition,
    eval_value_filter,
    timeframe_window,
)
from windtunnel.state import Delivery, Event, ProfileState

NOW = START + 10 * DAY


def ctx(profile: ProfileState | None = None, **kw: Any) -> EvalContext:
    return EvalContext(profile=profile or ProfileState(id="p"), now=kw.pop("now", NOW), **kw)


def iso(ts: int) -> str:
    from datetime import UTC, datetime

    return datetime.fromtimestamp(ts, UTC).isoformat()


T, F, U = Tri.TRUE, Tri.FALSE, Tri.UNKNOWN

VALUE_CASES: list[tuple[dict[str, Any], Any, Tri]] = [
    # existence
    ({"type": "existence", "operator": "is-set"}, "x", T),
    ({"type": "existence", "operator": "is-set"}, "", F),
    ({"type": "existence", "operator": "not-set"}, None, T),
    # strings, including missing values (positive tests fail, negations pass)
    ({"type": "string", "operator": "equals", "value": "gold"}, "gold", T),
    ({"type": "string", "operator": "not-equals", "value": "gold"}, "silver", T),
    ({"type": "string", "operator": "contains", "value": "ol"}, "gold", T),
    ({"type": "string", "operator": "not-contains", "value": "ol"}, "gold", F),
    ({"type": "string", "operator": "starts-with", "value": "go"}, "gold", T),
    ({"type": "string", "operator": "not-starts-with", "value": "go"}, "gold", F),
    ({"type": "string", "operator": "ends-with", "value": "ld"}, "gold", T),
    ({"type": "string", "operator": "not-ends-with", "value": "ld"}, "gold", F),
    ({"type": "string", "operator": "regex", "value": "^g.l"}, "gold", T),
    ({"type": "string", "operator": "nregex", "value": "^g.l"}, "gold", F),
    ({"type": "string", "operator": "in", "value": ["a", "gold"]}, "gold", T),
    ({"type": "string", "operator": "not-in", "value": ["a", "gold"]}, "gold", F),
    ({"type": "string", "operator": "in", "value": ["a"]}, None, F),
    ({"type": "string", "operator": "equals", "value": "gold"}, None, F),
    ({"type": "string", "operator": "not-equals", "value": "gold"}, None, T),
    ({"type": "string", "operator": "sounds-like", "value": "gold"}, "gold", U),
    # numbers
    ({"type": "numeric", "operator": "equals", "value": 3}, 3, T),
    ({"type": "numeric", "operator": "not-equals", "value": 3}, "3", F),
    ({"type": "numeric", "operator": "greater-than", "value": 3}, 4, T),
    ({"type": "numeric", "operator": "greater-than-or-equal", "value": 3}, 3, T),
    ({"type": "numeric", "operator": "less-than", "value": 3}, 3, F),
    ({"type": "numeric", "operator": "less-than-or-equal", "value": 3}, 3, T),
    ({"type": "numeric", "operator": "between", "start": 1, "end": 5}, 5, T),
    ({"type": "numeric", "operator": "between", "start": 1, "end": 5}, None, F),
    ({"type": "numeric", "operator": "greater-than", "value": 3}, "not a number", F),
    ({"type": "numeric", "operator": "greater-than", "value": 3}, True, F),  # bools are not numbers
    ({"type": "numeric", "operator": "modulo", "value": 3}, 3, U),
    # booleans and lists
    ({"type": "boolean", "operator": "equals", "value": True}, True, T),
    ({"type": "boolean", "operator": "equals", "value": True}, "true", F),
    ({"type": "boolean", "operator": "xor", "value": True}, True, U),
    ({"type": "list", "operator": "contains", "value": "red"}, ["red", "blue"], T),
    ({"type": "list", "operator": "not-contains", "value": "red"}, ["blue"], T),
    ({"type": "list", "operator": "contains", "value": "red"}, "red", F),  # not a list
    ({"type": "list", "operator": "length", "value": 1}, ["x"], U),
    # dates
    ({"type": "date", "operator": "before", "date": iso(NOW)}, iso(NOW - DAY), T),
    ({"type": "date", "operator": "after", "date": iso(NOW)}, iso(NOW - DAY), F),
    ({"type": "date", "operator": "after", "date": iso(NOW)}, None, F),
    (
        {
            "type": "date",
            "operator": "between-static",
            "start": iso(NOW - 2 * DAY),
            "end": iso(NOW),
        },
        iso(NOW - DAY),
        T,
    ),
    ({"type": "date", "operator": "in-the-last", "unit": "day", "quantity": 2}, iso(NOW - DAY), T),
    (
        {"type": "date", "operator": "in-the-last", "unit": "day", "quantity": 2},
        iso(NOW - 3 * DAY),
        F,
    ),
    (
        {"type": "date", "operator": "in-the-next", "unit": "week", "quantity": 1},
        iso(NOW + 3 * DAY),
        T,
    ),
    ({"type": "date", "operator": "at-least", "unit": "day", "quantity": 2}, iso(NOW - 3 * DAY), T),
    ({"type": "date", "operator": "at-least", "unit": "day", "quantity": 2}, iso(NOW - DAY), F),
    (
        {"type": "date", "operator": "between", "unit": "day", "start": 1, "end": 5},
        iso(NOW - 3 * DAY),
        T,
    ),
    (
        {"type": "date", "operator": "between", "unit": "day", "start": 1, "end": 5},
        iso(NOW - 6 * DAY),
        F,
    ),
    ({"type": "date", "operator": "in-the-last", "unit": "fortnight", "quantity": 2}, iso(NOW), U),
    ({"type": "date", "operator": "anniversary"}, iso(NOW), U),
    ({"type": "date", "operator": "calendar-month", "value": 1}, iso(NOW), U),
    (
        {"type": "date", "operator": "before", "date": iso(NOW)},
        "2027-01-01T00:00:00Z",
        T,
    ),  # Z suffix
    ({"type": "date", "operator": "before", "date": iso(NOW)}, "not a date", F),
    ({"type": "geo", "operator": "within"}, "x", U),
]


@pytest.mark.parametrize(("flt", "value", "expected"), VALUE_CASES, ids=lambda x: str(x)[:40])
def test_value_filter(flt: dict[str, Any], value: Any, expected: Tri) -> None:
    c = ctx()
    assert eval_value_filter(flt, value, c) is expected
    assert bool(c.unknown_features) is (expected is U)


@pytest.mark.parametrize(
    ("tf", "expected"),
    [
        (None, (None, NOW)),
        ({"type": "date", "operator": "alltime"}, (None, NOW)),
        ({"type": "date", "operator": "alltime-until-now"}, (None, NOW)),
        ({"type": "date", "operator": "flow-start"}, (NOW - HOUR + 1, NOW)),
        (
            {"type": "date", "operator": "in-the-last", "unit": "hour", "quantity": 3},
            (NOW - 3 * HOUR, NOW),
        ),
        ({"type": "date", "operator": "at-least", "unit": "day", "quantity": 1}, (None, NOW - DAY)),
        (
            {"type": "date", "operator": "between", "unit": "day", "start": 5, "end": 1},
            (NOW - 5 * DAY, NOW - DAY),
        ),
        ({"type": "date", "operator": "before", "date": iso(NOW - DAY)}, (None, NOW - DAY)),
        ({"type": "date", "operator": "after", "date": iso(NOW - DAY)}, (NOW - DAY, NOW)),
        (
            {
                "type": "date",
                "operator": "between-static",
                "start": iso(NOW - DAY),
                "end": iso(NOW + DAY),
            },
            (NOW - DAY, NOW),
        ),
        ({"type": "date", "operator": "in-the-last", "unit": "year", "quantity": 1}, None),
        ({"type": "date", "operator": "anniversary"}, None),
    ],
)
def test_timeframe_window(
    tf: dict[str, Any] | None, expected: tuple[int | None, int] | None
) -> None:
    assert timeframe_window(tf, ctx(run_entered_at=NOW - HOUR)) == expected


def cond(c: dict[str, Any], profile: ProfileState | None = None, **kw: Any) -> tuple[Tri, set[str]]:
    context = ctx(profile, **kw)
    return eval_condition(c, context), context.unknown_features


class TestConditionTypes:
    def test_profile_property_nested_key(self) -> None:
        p = ProfileState(id="p", properties={"tier": "gold"})
        c = {
            "type": "profile-property",
            "property": "properties['tier']",
            "filter": {"type": "string", "operator": "equals", "value": "gold"},
        }
        assert cond(c, p)[0] is T

    def test_group_membership_with_timeframe(self) -> None:
        p = ProfileState(id="p", lists={"L": NOW - 5 * DAY}, segments={"S": NOW - HOUR})
        recent = {"type": "date", "operator": "in-the-last", "unit": "day", "quantity": 1}
        assert (
            cond(
                {
                    "type": "profile-group-membership",
                    "is_member": True,
                    "group_ids": ["L"],
                    "timeframe_filter": recent,
                },
                p,
            )[0]
            is F
        )
        assert (
            cond(
                {
                    "type": "profile-group-membership",
                    "is_member": True,
                    "group_ids": ["L", "S"],
                    "timeframe_filter": recent,
                },
                p,
            )[0]
            is T
        )
        assert (
            cond({"type": "profile-group-membership", "is_member": False, "group_ids": ["L"]}, p)[0]
            is F
        )
        bad = {
            "type": "profile-group-membership",
            "is_member": True,
            "group_ids": ["L"],
            "timeframe_filter": {"type": "date", "operator": "anniversary"},
        }
        assert cond(bad, p) == (U, {"membership:timeframe"})

    @pytest.mark.parametrize(
        ("channel", "can_receive", "subscription", "email_status", "sms_status", "expected"),
        [
            ("email", True, "subscribed", "subscribed", "never_subscribed", T),
            ("email", True, "subscribed", "never_subscribed", "never_subscribed", F),
            ("email", True, "never_subscribed", "never_subscribed", "never_subscribed", T),
            ("email", False, "unsubscribed", "unsubscribed", "never_subscribed", T),
            ("email", False, "any", "suppressed", "never_subscribed", T),
            ("sms", True, "subscribed", "never_subscribed", "subscribed", T),
            ("sms", True, "any", "subscribed", "unsubscribed", F),
            ("push", True, "any", "subscribed", "subscribed", U),
            ("email", True, "unsubscribed", "subscribed", "subscribed", U),
        ],
    )
    def test_consent(
        self,
        channel: str,
        can_receive: bool,
        subscription: str,
        email_status: str,
        sms_status: str,
        expected: Tri,
    ) -> None:
        p = ProfileState(
            id="p",
            email="p@example.com",
            phone_number="+16175550100",
            email_consent=email_status,  # type: ignore[arg-type]
            sms_consent=sms_status,  # type: ignore[arg-type]
        )
        c = {
            "type": "profile-marketing-consent",
            "consent": {
                "channel": channel,
                "can_receive_marketing": can_receive,
                "consent_status": {"subscription": subscription},
            },
        }
        assert cond(c, p)[0] is expected

    def test_consent_method_filters_are_unknown(self) -> None:
        c = {
            "type": "profile-marketing-consent",
            "consent": {
                "channel": "email",
                "can_receive_marketing": True,
                "consent_status": {
                    "subscription": "subscribed",
                    "filters": [{"field": "method", "operator": "equals", "value": "form"}],
                },
            },
        }
        assert cond(c)[0] is U

    def test_metric_count_with_nested_event_property(self) -> None:
        p = ProfileState(id="p")
        p.add_event(Event(NOW - HOUR, M["order"], {"Shipping": {"Country": "US"}}))
        p.add_event(Event(NOW - 2 * HOUR, M["order"], {"Shipping": {"Country": "CA"}}))
        c = {
            "type": "profile-metric",
            "metric_id": M["order"],
            "measurement": "count",
            "measurement_filter": {"type": "numeric", "operator": "equals", "value": 1},
            "timeframe_filter": {
                "type": "date",
                "operator": "in-the-last",
                "unit": "day",
                "quantity": 1,
            },
            "metric_filters": [
                {
                    "property": "Shipping.Country",
                    "filter": {"type": "string", "operator": "equals", "value": "US"},
                }
            ],
        }
        assert cond(c, p)[0] is T

    def test_metric_unknown_measurement_and_funnel(self) -> None:
        base = {
            "type": "profile-metric",
            "metric_id": M["order"],
            "measurement_filter": {"type": "numeric", "operator": "equals", "value": 0},
        }
        assert cond({**base, "measurement": "average"})[0] is U
        assert cond({**base, "measurement": "count", "steps": []})[0] is U
        assert (
            cond(
                {
                    **base,
                    "measurement": "count",
                    "timeframe_filter": {"type": "date", "operator": "anniversary"},
                }
            )[0]
            is U
        )

    def test_metric_filter_unknown_propagates(self) -> None:
        p = ProfileState(id="p")
        p.add_event(Event(NOW - HOUR, M["order"], {"x": 1}))
        c = {
            "type": "profile-metric",
            "metric_id": M["order"],
            "measurement": "count",
            "measurement_filter": {"type": "numeric", "operator": "equals", "value": 1},
            "metric_filters": [
                {"property": "x", "filter": {"type": "numeric", "operator": "modulo", "value": 2}}
            ],
        }
        assert cond(c, p)[0] is U

    def test_not_in_flow_without_flow_context(self) -> None:
        assert cond({"type": "profile-not-in-flow"})[0] is U

    @pytest.mark.parametrize(
        ("ctype", "channel"), [("profile-not-sent-sms", "sms"), ("profile-not-sent-push", "push")]
    )
    def test_not_sent_other_channels(self, ctype: str, channel: str) -> None:
        p = ProfileState(id="p")
        p.deliveries.append(Delivery(NOW - HOUR, "p", channel, "flow", "F", "1", "x"))
        assert (
            cond(
                {
                    "type": ctype,
                    "timeframe_filter": {
                        "type": "date",
                        "operator": "in-the-last",
                        "unit": "day",
                        "quantity": 1,
                    },
                },
                p,
            )[0]
            is F
        )
        assert (
            cond(
                {
                    "type": ctype,
                    "timeframe_filter": {
                        "type": "date",
                        "operator": "at-least",
                        "unit": "day",
                        "quantity": 1,
                    },
                },
                p,
            )[0]
            is T
        )

    def test_sample_needs_integer_percentage(self) -> None:
        assert cond({"type": "profile-sample", "percentage": "50"}, flow_id="F")[0] is U
        assert cond({"type": "profile-sample", "percentage": 100}, flow_id="F")[0] is T
        assert cond({"type": "profile-sample", "percentage": 0}, flow_id="F")[0] is F

    def test_metric_property_needs_trigger_event_and_matching_metric(self) -> None:
        c = {
            "type": "metric-property",
            "metric_id": M["cart"],
            "field": "$value",
            "filter": {"type": "numeric", "operator": "greater-than", "value": 1},
        }
        assert cond(c)[0] is U
        assert cond(c, trigger_event=Event(NOW, M["order"], {"$value": 5}))[0] is F

    def test_unknown_condition_type_is_reported(self) -> None:
        result, features = cond({"type": "profile-predictive-analytics"})
        assert result is U and features == {"condition:profile-predictive-analytics"}

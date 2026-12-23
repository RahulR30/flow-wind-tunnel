"""Build src/windtunnel/data/demo_account.json: a realistic, fully synthetic Klaviyo account.

"Juniper Outdoor Co." is fictional. Its flows follow the standard Klaviyo playbook (welcome,
browse/cart/checkout abandonment, post-purchase, VIP, birthday) and contain the kind of subtle
issues real accounts accumulate. Every definition uses the exact JSON shape of
``GET /api/flows/{id}?additional-fields[flow]=definition`` (API revision 2026-10-15) and is
validated against Klaviyo's published OpenAPI schema in tests/test_fixture_schema.py.

Run:  uv run python scripts/build_demo_snapshot.py
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

OUT = Path(__file__).resolve().parent.parent / "src" / "windtunnel" / "data" / "demo_account.json"

M = {
    "Viewed Product": "VwPr7Q",
    "Added to Cart": "AdCt3K",
    "Started Checkout": "StCk9M",
    "Placed Order": "PlOr2X",
    "Received Email": "RcEm5T",
    "Received SMS": "RcSm8B",
}
LISTS = {"Newsletter": "LsNw4A", "SMS Subscribers": "LsSm6C"}
SEGMENTS = {"VIP Customers": "SgVp1D", "Engaged 90 Days": "SgEn2E"}


def group(*conditions: dict[str, Any]) -> dict[str, Any]:
    return {"conditions": list(conditions)}


def flt(*groups: dict[str, Any]) -> dict[str, Any]:
    return {"condition_groups": list(groups)}


def zero_since_flow_start(metric: str) -> dict[str, Any]:
    return {
        "type": "profile-metric",
        "metric_id": M[metric],
        "measurement": "count",
        "measurement_filter": {"type": "numeric", "operator": "equals", "value": 0},
        "timeframe_filter": {"type": "date", "operator": "flow-start"},
    }


def not_in_flow_days(days: int) -> dict[str, Any]:
    return {
        "type": "profile-not-in-flow",
        "timeframe_filter": {
            "type": "date",
            "operator": "in-the-last",
            "unit": "day",
            "quantity": days,
        },
    }


def delay(
    aid: str, nxt: str | None, value: int, unit: str = "hours", **extra: Any
) -> dict[str, Any]:
    data: dict[str, Any] = {"unit": unit, "value": value, "timezone": "profile"}
    data.update(extra)
    return {"id": aid, "type": "time-delay", "links": {"next": nxt}, "data": data}


def email(
    aid: str,
    nxt: str | None,
    name: str,
    subject: str,
    *,
    smart: bool = True,
    transactional: bool = False,
    filters: dict[str, Any] | None = None,
    status: str = "live",
) -> dict[str, Any]:
    return {
        "id": aid,
        "type": "send-email",
        "links": {"next": nxt},
        "data": {
            "status": status,
            "message": {
                "name": name,
                "subject_line": subject,
                "from_email": "hello@juniper-outdoor.example",
                "from_label": "Juniper Outdoor Co.",
                "template_id": f"Tm{aid}",
                "smart_sending_enabled": smart,
                "transactional": transactional,
                "add_tracking_params": True,
                "additional_filters": filters,
            },
        },
    }


def sms(aid: str, nxt: str | None, name: str, body: str, *, smart: bool = True) -> dict[str, Any]:
    return {
        "id": aid,
        "type": "send-sms",
        "links": {"next": nxt},
        "data": {
            "status": "live",
            "message": {
                "name": name,
                "body": body,
                "smart_sending_enabled": smart,
                "transactional": False,
            },
        },
    }


def flow(fid: str, name: str, definition: dict[str, Any], status: str = "live") -> dict[str, Any]:
    return {"id": fid, "name": name, "status": status, "definition": definition}


FLOWS = [
    flow(
        "FlWelc01",
        "Welcome Series",
        {
            "triggers": [{"type": "list", "id": LISTS["Newsletter"]}],
            "profile_filter": None,
            "entry_action_id": "1001",
            "reentry_criteria": {"duration": 1, "unit": "alltime"},
            "actions": [
                # Klaviyo commonly advises turning Smart Sending off for welcome email #1.
                email(
                    "1001",
                    "1002",
                    "Welcome #1 - Your 10% code",
                    "Welcome to Juniper - here's 10% off",
                    smart=False,
                ),
                delay("1002", "1003", 2, "days", delay_until_time="10:00:00"),
                email(
                    "1003",
                    "1004",
                    "Welcome #2 - Our story",
                    "Why we make gear that lasts",
                    filters=flt(group(zero_since_flow_start("Placed Order"))),
                ),
                delay("1004", "1005", 3, "days", delay_until_time="10:00:00"),
                email(
                    "1005",
                    None,
                    "Welcome #3 - Bestsellers",
                    "Our most-loved trail gear",
                    filters=flt(group(zero_since_flow_start("Placed Order"))),
                ),
            ],
        },
    ),
    flow(
        "FlBrws02",
        "Browse Abandonment",
        {
            "triggers": [{"type": "metric", "id": M["Viewed Product"], "trigger_filter": None}],
            # Issue: excludes later purchases but not later cart/checkout activity, so
            # high-intent shoppers still get the low-intent browse email.
            "profile_filter": flt(
                group(not_in_flow_days(14)),
                group(zero_since_flow_start("Placed Order")),
                group(
                    {
                        "type": "profile-marketing-consent",
                        "consent": {
                            "channel": "email",
                            "can_receive_marketing": True,
                            "consent_status": {"subscription": "any", "filters": None},
                        },
                    }
                ),
            ),
            "entry_action_id": "2001",
            "reentry_criteria": None,
            "actions": [
                delay("2001", "2002", 1, "hours"),
                email(
                    "2002",
                    None,
                    "Browse #1 - Still thinking it over?",
                    "Still thinking about the {{ event.ProductName }}?",
                ),
            ],
        },
    ),
    flow(
        "FlCart03",
        "Abandoned Cart",
        {
            "triggers": [{"type": "metric", "id": M["Added to Cart"], "trigger_filter": None}],
            "profile_filter": flt(
                group(not_in_flow_days(7)),
                group(zero_since_flow_start("Started Checkout")),
                group(zero_since_flow_start("Placed Order")),
            ),
            "entry_action_id": "3001",
            "reentry_criteria": None,
            "actions": [
                delay("3001", "3002", 4, "hours"),
                # Issue: marked transactional, which bypasses consent and Smart Sending.
                # Cart reminders are marketing under Klaviyo's transactional-email policy.
                email(
                    "3002",
                    None,
                    "Cart #1 - You left something behind",
                    "Your cart is waiting",
                    transactional=True,
                ),
            ],
        },
    ),
    flow(
        "FlChkt04",
        "Abandoned Checkout",
        {
            "triggers": [{"type": "metric", "id": M["Started Checkout"], "trigger_filter": None}],
            # Issue: no "Placed Order zero times since starting this flow" exit, so buyers
            # can still get the reminder after paying.
            "profile_filter": flt(group(not_in_flow_days(7))),
            "entry_action_id": "4001",
            "reentry_criteria": None,
            "actions": [
                delay("4001", "4002", 2, "hours"),
                email("4002", "4003", "Checkout #1 - Complete your order", "You're one step away"),
                delay("4003", "4004", 1, "days"),
                {
                    "id": "4004",
                    "type": "conditional-split",
                    "links": {"next_if_true": "4005", "next_if_false": "4006"},
                    "data": {
                        "profile_filter": flt(
                            group(
                                {
                                    "type": "profile-metric",
                                    "metric_id": M["Placed Order"],
                                    "measurement": "count",
                                    "measurement_filter": {
                                        "type": "numeric",
                                        "operator": "greater-than",
                                        "value": 0,
                                    },
                                    "timeframe_filter": {"type": "date", "operator": "alltime"},
                                }
                            )
                        )
                    },
                },
                email(
                    "4005", None, "Checkout #2 - Returning customer", "Your gear is still reserved"
                ),
                email(
                    "4006",
                    None,
                    "Checkout #2 - First order incentive",
                    "Here's free shipping to finish up",
                ),
            ],
        },
    ),
    flow(
        "FlPost05",
        "Post-Purchase",
        {
            "triggers": [{"type": "metric", "id": M["Placed Order"], "trigger_filter": None}],
            "profile_filter": None,
            "entry_action_id": "5001",
            "reentry_criteria": None,
            "actions": [
                email(
                    "5001",
                    "5002",
                    "Post-Purchase #1 - Thank you",
                    "Thanks for your order, {{ first_name }}!",
                    smart=False,
                ),
                delay("5002", "5003", 5, "days"),
                email("5003", None, "Post-Purchase #2 - Care guide", "How to make your gear last"),
            ],
        },
    ),
    flow(
        "FlVip006",
        "VIP Welcome",
        {
            "triggers": [{"type": "segment", "id": SEGMENTS["VIP Customers"]}],
            "profile_filter": None,
            "entry_action_id": "6001",
            "reentry_criteria": {"duration": 1, "unit": "alltime"},
            "actions": [
                email(
                    "6001",
                    "6002",
                    "VIP #1 - You're in",
                    "Welcome to Juniper Summit Club",
                    smart=False,
                ),
                sms(
                    "6002",
                    None,
                    "VIP #1 SMS",
                    "Juniper: you're a Summit Club member! Early access starts Fri.",
                ),
            ],
        },
    ),
    flow(
        "FlBday07",
        "Birthday",
        {
            "triggers": [
                {
                    "type": "date",
                    "date_field_type": "profile-property",
                    "date_profile_property": "properties['birthday']",
                    "timedelta_unit_before_date": "days",
                    "timedelta_value_before_date": 0,
                    "recurrence_frequency": "annually",
                    "timezone": "profile",
                    "trigger_time": "09:00:00",
                }
            ],
            "profile_filter": None,
            "entry_action_id": "7001",
            "reentry_criteria": None,
            "actions": [
                email("7001", None, "Birthday - A gift for you", "Happy birthday from Juniper"),
            ],
        },
    ),
]

SNAPSHOT = {
    "format_version": 1,
    "account_name": "Juniper Outdoor Co. (synthetic demo)",
    "timezone": "America/New_York",
    "api_revision": "2026-10-15",
    "metrics": [{"id": v, "name": k} for k, v in M.items()],
    "lists": [{"id": v, "name": k} for k, v in LISTS.items()],
    "segments": [
        {
            "id": SEGMENTS["VIP Customers"],
            "name": "VIP Customers",
            "definition": flt(
                group(
                    {
                        "type": "profile-metric",
                        "metric_id": M["Placed Order"],
                        "measurement": "count",
                        "measurement_filter": {
                            "type": "numeric",
                            "operator": "greater-than-or-equal",
                            "value": 3,
                        },
                        "timeframe_filter": {"type": "date", "operator": "alltime"},
                    }
                )
            ),
        },
        {
            "id": SEGMENTS["Engaged 90 Days"],
            "name": "Engaged 90 Days",
            "definition": flt(
                group(
                    {
                        "type": "profile-metric",
                        "metric_id": M["Viewed Product"],
                        "measurement": "count",
                        "measurement_filter": {
                            "type": "numeric",
                            "operator": "greater-than",
                            "value": 0,
                        },
                        "timeframe_filter": {
                            "type": "date",
                            "operator": "in-the-last",
                            "unit": "day",
                            "quantity": 90,
                        },
                    }
                )
            ),
        },
    ],
    "flows": FLOWS,
}

if __name__ == "__main__":
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(SNAPSHOT, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {OUT}")

"""Create the four small test flows of docs/VERIFY.md in a Klaviyo account, through the API.

    uv run python scripts/build_test_flows.py          # dry run: prints what it would create
    uv run python scripts/build_test_flows.py --yes    # creates them

Needs a private key with Flows, Templates and Lists write access, plus Metrics read (Accounts
read is optional: it supplies the default sender). Every action is created in **draft**, so
nothing can send until you set the messages live yourself. Flows whose name already exists are
skipped, so running it twice does not duplicate anything.

Created: one plain template ("WT test email"), a list ("WT Browsers") and the flows
"WT Welcome", "WT Browse", "WT Checkout" and "WT Birthday". The A/B test on Checkout #1 is
left for the Klaviyo UI on purpose: pulling it afterwards shows what the UI stores.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Mapping
from typing import Any

from windtunnel.fixes import to_create_definition

TEMPLATE_NAME = "WT test email"
LIST_NAME = "WT Browsers"
TEMPLATE_HTML = """<html><body>
<p>Flow Wind Tunnel live test message. You received this because you are testing your own
Klaviyo account.</p>
<p>{% unsubscribe %}</p>
<p>{{ organization.name }}, {{ organization.full_address }}</p>
</body></html>"""


def _placed_order_zero_since_start(placed_order: str) -> dict[str, Any]:
    return {
        "condition_groups": [
            {
                "conditions": [
                    {
                        "type": "profile-metric",
                        "metric_id": placed_order,
                        "measurement": "count",
                        "measurement_filter": {"type": "numeric", "operator": "equals", "value": 0},
                        "timeframe_filter": {"type": "date", "operator": "flow-start"},
                        "metric_filters": None,
                    }
                ]
            }
        ]
    }


def _email(
    aid: str, name: str, nxt: str | None, template_id: str, sender: Mapping[str, Any]
) -> dict[str, Any]:
    return {
        "id": aid,
        "type": "send-email",
        "links": {"next": nxt},
        "data": {
            "status": "draft",
            "message": {
                "name": name,
                "subject_line": f"[WT test] {name}",
                "preview_text": "Flow Wind Tunnel live test",
                "from_email": sender.get("from_email"),
                "from_label": sender.get("from_label"),
                "template_id": template_id,
                "smart_sending_enabled": True,
                "transactional": False,
            },
        },
    }


def verify_flow_definitions(
    metrics: Mapping[str, str],
    email_list: str,
    browsers_list: str,
    template_id: str,
    sender: Mapping[str, Any] | None = None,
) -> dict[str, dict[str, Any]]:
    """The four flows, as definitions in the shape ``GET /api/flows/{id}`` returns.

    ``to_create_definition`` turns each into a create payload (temporary ids, all draft).
    """
    s = sender or {}
    placed = metrics["Placed Order"]
    return {
        "WT Welcome": {
            "triggers": [{"type": "list", "id": email_list}],
            "profile_filter": None,
            "reentry_criteria": {"unit": "alltime", "duration": 1},
            "entry_action_id": "w1",
            "actions": [
                _email("w1", "Welcome #1", "w2", template_id, s),
                {
                    "id": "w2",
                    "type": "time-delay",
                    "links": {"next": "w3"},
                    "data": {
                        "unit": "days",
                        "value": 1,
                        "timezone": "profile",
                        "delay_until_time": "10:00:00",
                    },
                },
                _email("w3", "Welcome #2", None, template_id, s),
            ],
        },
        "WT Browse": {
            "triggers": [
                {"type": "metric", "id": metrics["Viewed Product"], "trigger_filter": None}
            ],
            "profile_filter": _placed_order_zero_since_start(placed),
            "entry_action_id": "b1",
            "actions": [
                {
                    "id": "b1",
                    "type": "time-delay",
                    "links": {"next": "b2"},
                    "data": {"unit": "hours", "value": 1, "timezone": "profile"},
                },
                _email("b2", "Browse #1", "b3", template_id, s),
                {
                    "id": "b3",
                    "type": "list-update",
                    "links": {"next": None},
                    "data": {
                        "name": f"Add to {LIST_NAME}",
                        "on_execution": True,
                        "list_id": browsers_list,
                        "status": "draft",
                    },
                },
            ],
        },
        "WT Checkout": {
            "triggers": [
                {"type": "metric", "id": metrics["Started Checkout"], "trigger_filter": None}
            ],
            "profile_filter": None,
            "entry_action_id": "c1",
            "actions": [
                {
                    "id": "c1",
                    "type": "time-delay",
                    "links": {"next": "c2"},
                    "data": {"unit": "hours", "value": 2, "timezone": "profile"},
                },
                _email("c2", "Checkout #1", "c3", template_id, s),
                {
                    "id": "c3",
                    "type": "conditional-split",
                    "links": {"next_if_true": "c4", "next_if_false": "c5"},
                    "data": {"profile_filter": _placed_order_zero_since_start(placed)},
                },
                _email("c4", "Checkout #2 - still deciding?", None, template_id, s),
                _email("c5", "Thanks for your order", None, template_id, s),
            ],
        },
        "WT Birthday": {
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
            # Klaviyo rejects a date-triggered flow without exactly one "target-date" action
            # (live, 2026-12-24). It is the help center's "target date delay": an anchor that
            # waits until the date property's day at target_time.
            "entry_action_id": "d0",
            "actions": [
                {
                    "id": "d0",
                    "type": "target-date",
                    "links": {"next": "d1"},
                    "data": {"timezone": "profile", "target_time": "09:00:00"},
                },
                _email("d1", "Happy birthday", None, template_id, s),
            ],
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--yes", action="store_true", help="Create them (default: dry run).")
    args = parser.parse_args()

    from windtunnel.klaviyo import KlaviyoClient, KlaviyoError

    with KlaviyoClient() as client:
        sdk, models = client._sdk, client._models
        metric_ids = {m.name: m.id for m in client.metrics()}
        need = ("Viewed Product", "Started Checkout", "Placed Order")
        if missing := [n for n in need if n not in metric_ids]:
            print(f"Missing metrics {missing}: send one event of each first (VERIFY.md 0.3).")
            return 2
        lists = {lst.name: lst.id for lst in client.lists()}
        if "Email List" not in lists:
            print("No list named 'Email List'.")
            return 2
        existing = {f["attributes"].get("name") for f in client.flow_summaries()}

        sender: dict[str, Any] = {}
        try:
            account = client._call("default", sdk.Accounts.get_accounts)["data"][0]["attributes"]
            info = account.get("contact_information") or {}
            sender = {
                "from_email": info.get("default_sender_email"),
                "from_label": info.get("default_sender_name") or info.get("organization_name"),
            }
        except KlaviyoError as exc:
            print(f"Could not read the account's default sender ({exc}); leaving it blank.")

        if not args.yes:
            defs = verify_flow_definitions(
                metric_ids, lists["Email List"], "<new list>", "<new>", sender
            )
            for name, definition in defs.items():
                verb = "skip (exists)" if name in existing else "create"
                print(f"{verb}: {name}")
                print(json.dumps(to_create_definition(definition), indent=1)[:1500])
            print("Dry run. Add --yes to create the template, list and flows (all draft).")
            return 0

        templates = {
            t["attributes"].get("name"): t["id"]
            for t in client._paginate(sdk.Templates.get_templates)
        }
        template_id = templates.get(TEMPLATE_NAME)
        if template_id is None:
            body = {
                "data": {
                    "type": "template",
                    "attributes": {
                        "name": TEMPLATE_NAME,
                        "editor_type": "CODE",
                        "html": TEMPLATE_HTML,
                    },
                }
            }
            query = models.TemplateCreateHtmlOrDndQuery.from_dict(body)
            template_id = client._call("default", sdk.Templates.create_template, query)["data"][
                "id"
            ]
            print(f"created template {template_id}")
        browsers = lists.get(LIST_NAME)
        if browsers is None:
            body = {"data": {"type": "list", "attributes": {"name": LIST_NAME}}}
            query = models.ListCreateQuery.from_dict(body)
            browsers = client._call("default", sdk.Lists.create_list, query)["data"]["id"]
            print(f"created list {LIST_NAME} {browsers}")

        defs = verify_flow_definitions(
            metric_ids, lists["Email List"], browsers, template_id, sender
        )
        for name, definition in defs.items():
            if name in existing:
                print(f"skipped {name}: a flow with that name exists")
                continue
            created = client.create_flow(name, definition)
            data = created.get("data") or {}
            status = (data.get("attributes") or {}).get("status")
            print(f"created flow {name}: id {data.get('id')}, flow status {status!r}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

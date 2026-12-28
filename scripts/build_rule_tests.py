"""Create the small test flows that check single simulator rules against Klaviyo (docs/VERIFY.md).

    uv run python scripts/build_rule_tests.py             # dry run: what it would create
    uv run python scripts/build_rule_tests.py --yes       # creates the flows, all in draft
    uv run python scripts/build_rule_tests.py --predict   # simulate the plan, print predictions

Each flow isolates one rule and records what happened in a profile property named ``wtr_...``,
which the API can read back, so checking a rule needs no email and no screenshot. Only one flow
contains an email, and the prediction is that it is not sent. Nothing here sends an event, adds
anyone to a list or sets anything live: ``PLAN`` is what a later, separate live run would do.

Needs the same key scopes as ``build_test_flows.py``. Flows whose name exists are skipped.
"""

from __future__ import annotations

import argparse
import ast
import copy
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from build_test_flows import TEMPLATE_NAME, _email

from windtunnel.engine import (
    AddToList,
    Scenario,
    SetProperty,
    SimConfig,
    Stimulus,
    TrackEvent,
    simulate,
)
from windtunnel.snapshot import AccountSnapshot, FlowRef, ListRef, MetricRef
from windtunnel.state import ProfileState

JSON = dict[str, Any]
LIST_NAME = "WTR Rule List"
PREFIX = "WTR "
CLEARED = "cleared"
DAY = 24 * 60


# ---------------------------------------------------------------------------------------
# Building blocks
# ---------------------------------------------------------------------------------------


def _set(aid: str, key: str, value: str, nxt: str | None = None) -> JSON:
    operation = {
        "operator": "create",  # Klaviyo refused "update" for these new properties
        "property_type": "string",
        "property_key": f"properties['{key}']",
        "property_value": value,
    }
    return {
        "id": aid,
        "type": "update-profile",
        "links": {"next": nxt},
        "data": {"profile_operations": [operation], "status": "draft"},
    }


def _wait(aid: str, minutes: int, nxt: str) -> JSON:
    return {
        "id": aid,
        "type": "time-delay",
        "links": {"next": nxt},
        "data": {"unit": "minutes", "value": minutes, "timezone": "profile"},
    }


def _all(*conditions: JSON) -> JSON:
    return {"condition_groups": [{"conditions": [c]} for c in conditions]}


def _prop(key: str, **value_filter: Any) -> JSON:
    return {"type": "profile-property", "property": f"properties['{key}']", "filter": value_filter}


def _equals(key: str, value: str) -> JSON:
    return _prop(key, type="string", operator="equals", value=value)


def _split(aid: str, condition: JSON, yes: str, no: str) -> JSON:
    return {
        "id": aid,
        "type": "conditional-split",
        "links": {"next_if_true": yes, "next_if_false": no},
        "data": {"profile_filter": _all(condition)},
    }


def _yes_no(key: str, condition: JSON) -> list[JSON]:
    """A split whose two paths write ``yes`` or ``no`` into ``key``."""
    return [_split("1", condition, "2", "3"), _set("2", key, "yes"), _set("3", key, "no")]


def _on_event(metric: str, case: str, actions: list[JSON], **rest: Any) -> JSON:
    """A flow started by ``metric`` events whose ``wt_case`` property equals ``case``."""
    condition = {
        "type": "metric-property",
        "metric_id": metric,
        "field": "wt_case",
        "filter": {"type": "string", "operator": "equals", "value": case},
    }
    trigger = {"type": "metric", "id": metric, "trigger_filter": _all(condition)}
    return {
        "triggers": [trigger],
        "profile_filter": None,
        "entry_action_id": actions[0]["id"],
        "actions": actions,
        **rest,
    }


def rule_flow_definitions(
    metrics: Mapping[str, str], rule_list: str, template_id: str, sender: Mapping[str, Any]
) -> dict[str, JSON]:
    """The test flows, in the shape ``GET /api/flows/{id}`` returns."""
    viewed, cart = metrics["Viewed Product"], metrics["Added to Cart"]

    def on_view(case: str, actions: list[JSON], **rest: Any) -> JSON:
        return _on_event(viewed, case, actions, **rest)

    email = _email("1", "Rule test: should not arrive", "2", template_id, sender)
    email["data"]["message"]["smart_sending_enabled"] = False  # only the filter can stop it
    email["data"]["message"]["additional_filters"] = _all(_equals("wtr_never_set", "yes"))

    def branch(order: int, name: str, nxt: str, condition: JSON | None) -> JSON:
        return {
            "branch_id": name,
            "name": name,
            "order": order,
            "is_else": condition is None,
            "branch_filter": _all(condition) if condition else None,
            "links": {"next": nxt},
        }

    both = _equals("wtr_branch_input", "both")
    is_set = _prop("wtr_branch_input", type="existence", operator="is-set")

    def two_branches(key: str, first: JSON, second: JSON) -> list[JSON]:
        branches = [branch(0, "a", "2", first), branch(1, "b", "3", second)]
        return [
            {
                "id": "1",
                "type": "multi-branch-split",
                "data": {"name": "Rule test", "branches": [*branches, branch(2, "c", "4", None)]},
            },
            _set("2", key, "first"),
            _set("3", key, "second"),
            _set("4", key, "else"),
        ]

    def missing(key: str, **value_filter: Any) -> JSON:
        return on_view("missing", _yes_no(key, _prop("wtr_never_set", **value_filter)))

    joined: JSON = {
        "triggers": [{"type": "list", "id": rule_list}],
        "profile_filter": None,
        "entry_action_id": "1",
    }
    leave = {
        "id": "3",
        "type": "list-update",
        "links": {"next": None},
        "data": {
            "name": f"Remove from {LIST_NAME}",
            "on_execution": False,
            "list_id": rule_list,
            "status": "draft",
        },
    }
    cart_since_start = {
        "type": "profile-metric",
        "metric_id": cart,
        "measurement": "count",
        "measurement_filter": {"type": "numeric", "operator": "greater-than", "value": 0},
        "timeframe_filter": {"type": "date", "operator": "flow-start"},
        "metric_filters": None,
    }
    not_in_flow = {
        "type": "profile-not-in-flow",
        "timeframe_filter": {
            "type": "date",
            "operator": "in-the-last",
            "unit": "day",
            "quantity": 1,
        },
    }
    until_time = _wait("1", 0, "2")
    until_time["data"].update(unit="days", delay_until_time="00:05:00")
    definitions = {
        "01 filter fails then passes": on_view(
            "filter",
            [
                _set("1", "wtr_filter_a", "ran", "2"),
                _wait("2", 10, "3"),
                _set("3", "wtr_filter_b", "ran", "4"),
                _wait("4", 10, "5"),
                _set("5", "wtr_filter_c", "ran", "6"),
                _wait("6", 10, "7"),
                _set("7", "wtr_filter_d", "ran"),
            ],
            profile_filter=_all(_equals("wtr_gate", "open")),
        ),
        "02 split while filter fails": on_view(
            "gated-split",
            [
                _wait("1", 10, "2"),
                _split("2", _equals("wtr_split_input", "yes"), "3", "5"),
                _wait("3", 10, "4"),
                _set("4", "wtr_gated_split", "yes"),
                _wait("5", 10, "6"),
                _set("6", "wtr_gated_split", "no"),
            ],
            profile_filter=_all(_equals("wtr_gate", "open")),
        ),
        "03 message filter fails": on_view("message", [email, _set("2", "wtr_message", "ran")]),
        "04 both branches match": on_view(
            "branch", two_branches("wtr_branch_specific_first", both, is_set)
        ),
        "05 both branches match, swapped": on_view(
            "branch", two_branches("wtr_branch_general_first", is_set, both)
        ),
        "06 rejoin list, default": {**joined, "actions": [_set("1", "wtr_list_default", "in")]},
        "07 rejoin list, allowed": {
            **joined,
            "reentry_criteria": {"unit": "alltime", "duration": 0},
            "actions": [_set("1", "wtr_list_allowed", "in", "2"), _wait("2", 15, "3"), leave],
        },
        "08 missing property, not equals": missing(
            "wtr_missing_not_equals", type="string", operator="not-equals", value="x"
        ),
        "09 missing property, not contains": missing(
            "wtr_missing_not_contains", type="string", operator="not-contains", value="x"
        ),
        "10 missing property, is false": missing(
            "wtr_missing_is_false", type="boolean", operator="equals", value=False
        ),
        "11 missing property, less than": missing(
            "wtr_missing_less_than", type="numeric", operator="less-than", value=5
        ),
        "12 trigger event counts": _on_event(
            cart,
            "start-count",
            [
                _wait("0", 5, "1"),
                *_yes_no("wtr_trigger_counts", cart_since_start),
            ],
        ),
        "13 not in this flow": on_view(
            "not-in-flow",
            [_wait("1", 5, "2"), _set("2", "wtr_not_in_flow", "ran")],
            profile_filter=_all(not_in_flow),
        ),
        "14 re-entry after 1 hour": on_view(
            "hourly",
            [_set("1", "wtr_hourly", "in")],
            reentry_criteria={"unit": "hour", "duration": 1},
        ),
        "15 two runs at once": on_view(
            "overlap", [_wait("1", 15, "2"), _set("2", "wtr_overlap", "ran")]
        ),
        "16 wait 0 days until 00:05": on_view("until", [until_time, _set("2", "wtr_until", "ran")]),
        "17 random sample repeats": on_view(
            "sample",
            [
                _split("1", {"type": "profile-sample", "percentage": 50}, "2", "3"),
                _set("2", "wtr_sample_yes", "ran"),
                _set("3", "wtr_sample_no", "ran"),
            ],
        ),
        "18 update seen by next step": on_view(
            "update",
            [
                _set("0", "wtr_fresh", "new", "1"),
                *_yes_no("wtr_update_seen", _equals("wtr_fresh", "new")),
            ],
        ),
    }
    return {PREFIX + name: definition for name, definition in definitions.items()}


# ---------------------------------------------------------------------------------------
# What a live run would do, per profile (minutes after T0), and what to read when
# ---------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Do:
    minute: int
    kind: str  # "set" (property), "event" (case), or "join" (the rule list)
    name: str = ""
    value: str = ""


PLAN: tuple[Do, ...] = (
    Do(-5, "set", "wtr_gate", "open"),
    Do(-5, "set", "wtr_split_input", "yes"),
    Do(-5, "set", "wtr_branch_input", "both"),
    Do(-5, "set", "wtr_fresh", "old"),
    *(
        Do(0, "event", case)
        for case in (
            *("filter", "gated-split", "message", "branch", "missing", "start-count"),
            *("not-in-flow", "hourly", "overlap", "until", "sample", "update"),
        )
    ),
    Do(0, "join"),
    Do(4, "set", "wtr_list_default", CLEARED),
    Do(4, "set", "wtr_list_allowed", CLEARED),
    Do(5, "join"),  # already on the list
    Do(5, "set", "wtr_gate", "closed"),
    Do(10, "set", "wtr_not_in_flow", CLEARED),
    Do(10, "set", "wtr_hourly", CLEARED),
    Do(10, "event", "overlap"),
    Do(10, "event", "sample"),
    Do(15, "set", "wtr_gate", "open"),
    Do(15, "event", "not-in-flow"),
    Do(20, "set", "wtr_overlap", CLEARED),
    Do(20, "join"),  # flow 07 took them off the list at minute 15
    Do(20, "event", "sample"),
    Do(30, "event", "hourly"),
    Do(70, "event", "hourly"),
)


@dataclass(frozen=True)
class Check:
    flow: str  # its number
    minute: int
    key: str


CHECKS: tuple[Check, ...] = (
    Check("01", 3, "wtr_filter_a"),
    Check("01", 14, "wtr_filter_b"),
    Check("01", 35, "wtr_filter_b"),
    Check("01", 35, "wtr_filter_c"),
    Check("01", 35, "wtr_filter_d"),
    Check("02", 25, "wtr_gated_split"),
    Check("03", 5, "wtr_message"),
    Check("04", 5, "wtr_branch_specific_first"),
    Check("05", 5, "wtr_branch_general_first"),
    Check("06", 3, "wtr_list_default"),
    Check("06", 9, "wtr_list_default"),
    Check("06", 25, "wtr_list_default"),
    Check("07", 3, "wtr_list_allowed"),
    Check("07", 9, "wtr_list_allowed"),
    Check("07", 25, "wtr_list_allowed"),
    Check("08", 5, "wtr_missing_not_equals"),
    Check("09", 5, "wtr_missing_not_contains"),
    Check("10", 5, "wtr_missing_is_false"),
    Check("11", 5, "wtr_missing_less_than"),
    Check("12", 9, "wtr_trigger_counts"),
    Check("13", 9, "wtr_not_in_flow"),
    Check("13", 25, "wtr_not_in_flow"),
    Check("14", 4, "wtr_hourly"),
    Check("14", 35, "wtr_hourly"),
    Check("14", 75, "wtr_hourly"),
    Check("15", 19, "wtr_overlap"),
    Check("15", 23, "wtr_overlap"),
    Check("15", 30, "wtr_overlap"),
    Check("16", 60, "wtr_until"),
    Check("16", DAY, "wtr_until"),
    Check("18", 5, "wtr_update_seen"),
)


def stimuli(metrics: Mapping[str, str], rule_list: str, person: str, t0: int) -> list[Stimulus]:
    out: list[Stimulus] = []
    for do in PLAN:
        when = t0 + do.minute * 60
        if do.kind == "set":
            out.append(SetProperty(when, person, do.name, do.value))
        elif do.kind == "join":
            out.append(AddToList(when, person, rule_list))
        else:
            metric = "Added to Cart" if do.name == "start-count" else "Viewed Product"
            out.append(TrackEvent(when, person, metrics[metric], {"wt_case": do.name}))
    return out


@dataclass(frozen=True)
class Prediction:
    checks: dict[Check, str | None]  # None = the property was never set
    sample: tuple[set[str], ...]  # per person, which of the two sample paths were taken
    sends: int
    exact: bool
    unknown: tuple[str, ...]


def predict(
    snapshot: AccountSnapshot, people: Sequence[str], t0: int, rule_list: str
) -> Prediction:
    """Simulate the plan on ``snapshot``'s WTR flows, treating them (and only them) as live."""
    flows = []
    for flow in snapshot.flows:
        if flow.name.startswith(PREFIX):
            definition = copy.deepcopy(flow.definition)
            _set_live(definition)
            update = {"status": "live", "definition": definition}
            flows.append(flow.model_copy(update=update))
    live = snapshot.model_copy(update={"flows": flows})
    metrics = {m.name: m.id for m in live.metrics}
    profiles = [ProfileState(id=p, email=f"{p}@example.com") for p in people]
    for profile in profiles:
        profile.timezone = snapshot.timezone
    plan = [s for p in people for s in stimuli(metrics, rule_list, p, t0)]
    result = simulate(live, Scenario(profiles, plan), SimConfig(start=t0 - 600, days=2))

    history: dict[str, dict[str, list[tuple[int, str]]]] = {p: {} for p in people}
    for s in plan:
        if isinstance(s, SetProperty):
            history[s.profile_id].setdefault(s.key, []).append((s.time, str(s.value)))
    for p in people:
        for t in result.trace_for(p):
            if t.kind == "update-profile" and "=" in t.detail:
                key, _, value = t.detail.partition("=")
                history[p].setdefault(key, []).append((t.time, ast.literal_eval(value)))

    def value_at(person: str, key: str, minute: int) -> str | None:
        seen = [e for e in history[person].get(key, []) if e[0] <= t0 + minute * 60]
        return max(seen, key=lambda e: e[0])[1] if seen else None

    checks: dict[Check, str | None] = {}
    for check in CHECKS:
        values = {value_at(p, check.key, check.minute) for p in people}
        assert len(values) == 1, f"{check}: test profiles differ: {values}"
        checks[check] = values.pop()
    sample = tuple({k for k in history[p] if k.startswith("wtr_sample_")} for p in people)
    unknown = tuple(sorted(f"{where} {what}" for where, what in result.unknown_features))
    return Prediction(checks, sample, len(result.deliveries), result.is_exact, unknown)


def _set_live(node: Any) -> None:
    if isinstance(node, dict):
        if node.get("status") == "draft":
            node["status"] = "live"
        for value in node.values():
            _set_live(value)
    elif isinstance(node, list):
        for value in node:
            _set_live(value)


def offline_snapshot(timezone: str = "America/Los_Angeles") -> tuple[AccountSnapshot, str]:
    """The planned flows as if Klaviyo stored them exactly as sent."""
    metrics = {"Viewed Product": "MV", "Added to Cart": "MC"}
    definitions = rule_flow_definitions(metrics, "LR", "T1", {"from_email": "me@example.com"})
    return AccountSnapshot(
        account_name="rule tests",
        timezone=timezone,
        metrics=[MetricRef(id=i, name=n) for n, i in metrics.items()],
        lists=[ListRef(id="LR", name=LIST_NAME)],
        flows=[
            FlowRef(id=f"F{n}", name=name, status="draft", definition=definition)
            for n, (name, definition) in enumerate(definitions.items())
        ],
    ), "LR"


def _print_predictions(snapshot: AccountSnapshot, rule_list: str) -> None:
    tz = ZoneInfo(snapshot.timezone)
    t0 = int(datetime(2026, 12, 29, 11, 0, tzinfo=tz).timestamp())
    result = predict(snapshot, [f"p{i}" for i in range(8)], t0, rule_list)
    names = {f.name[len(PREFIX) :][:2]: f.name for f in snapshot.flows if f.name.startswith(PREFIX)}
    for check, value in result.checks.items():
        when = "next day" if check.minute == DAY else f"minute {check.minute}"
        print(f"{names[check.flow]:38s} {when:10s} {check.key:27s} {value or '(not set)'}")
    print(f"17: paths taken per person: {[len(s) for s in result.sample]} (1 = same every time)")
    print(f"emails sent: {result.sends}; exact: {result.exact} {list(result.unknown)}")


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--yes", action="store_true", help="Create them (default: dry run).")
    parser.add_argument("--predict", action="store_true", help="Simulate the plan offline.")
    parser.add_argument("--snapshot", help="With --predict: use the WTR flows of this pull.")
    args = parser.parse_args()

    if args.predict:
        if args.snapshot:
            snapshot = AccountSnapshot.model_validate_json(Path(args.snapshot).read_text())
            rule_list = next(x.id for x in snapshot.lists if x.name == LIST_NAME)
        else:
            snapshot, rule_list = offline_snapshot()
        _print_predictions(snapshot, rule_list)
        return 0

    from windtunnel.klaviyo import KlaviyoClient, KlaviyoError

    with KlaviyoClient() as client:
        sdk, models = client._sdk, client._models
        metrics = {m.name: m.id for m in client.metrics()}
        if missing := [n for n in ("Viewed Product", "Added to Cart") if n not in metrics]:
            print(f"Missing metrics {missing}: see docs/VERIFY.md step 0.")
            return 2
        existing = {f["attributes"].get("name") for f in client.flow_summaries()}
        rule_list = next((x.id for x in client.lists() if x.name == LIST_NAME), None)
        template = next(
            (
                t["id"]
                for t in client._paginate(sdk.Templates.get_templates)
                if t["attributes"].get("name") == TEMPLATE_NAME
            ),
            None,
        )
        if template is None:
            print(f"No template named {TEMPLATE_NAME!r}: run build_test_flows.py first.")
            return 2
        account = client._call("default", sdk.Accounts.get_accounts)["data"][0]["attributes"]
        info = account.get("contact_information") or {}
        sender = {
            "from_email": info.get("default_sender_email"),
            "from_label": info.get("default_sender_name") or info.get("organization_name"),
        }
        if not args.yes:
            print(f"list {LIST_NAME}: {'exists' if rule_list else 'create'}")
            for name in rule_flow_definitions(metrics, "<new list>", template, sender):
                print(f"{'skip (exists)' if name in existing else 'create'}: {name}")
            print("Dry run. Add --yes to create the list and the flows (all draft).")
            return 0
        if rule_list is None:
            body = {"data": {"type": "list", "attributes": {"name": LIST_NAME}}}
            query = models.ListCreateQuery.from_dict(body)
            rule_list = client._call("default", sdk.Lists.create_list, query)["data"]["id"]
            print(f"created list {LIST_NAME}: {rule_list}")
        refused = 0
        for name, definition in rule_flow_definitions(metrics, rule_list, template, sender).items():
            if name in existing:
                print(f"skipped {name}: exists")
                continue
            try:
                data = client.create_flow(name, definition).get("data") or {}
            except KlaviyoError as exc:
                refused += 1
                print(f"REFUSED {name}: {exc}")
                continue
            status = (data.get("attributes") or {}).get("status")
            print(f"created {name}: id {data.get('id')}, status {status!r}")
    return 1 if refused else 0


if __name__ == "__main__":
    sys.exit(main())

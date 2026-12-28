"""Stress test: random accounts, an independent checker, deliberately broken flows, and scale.

Three parts, each with its own seeds so any failure can be replayed:

* **valid**: random but valid accounts. ``check_replay`` walks the trace of every profile and
  recomputes each step (who enters, which branch, when a delay ends, sent or skipped and why)
  from the raw Klaviyo JSON. It shares no code with the simulator, so the two agreeing means
  something. The fix planner, the report and the "create a copy" payload are checked as well.
* **broken**: the same accounts with random damage (missing keys, wrong types, dangling links,
  loops, nonsense values). The audit must finish and say what is wrong, never crash.
* **scale**: large populations, very long flows and accounts with many flows.

``tests/test_stress.py`` runs a small slice in CI. For a long run::

    uv run python tests/stress.py --accounts 2000
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import random
import signal
import sys
import time
import traceback
from collections import Counter, deque
from collections.abc import Callable, Mapping
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from windtunnel.analysis import Policy
from windtunnel.checks import definition_problem
from windtunnel.cli import DEMO_SNAPSHOT
from windtunnel.engine import (
    AddToList,
    Scenario,
    SetConsent,
    SetProperty,
    SimConfig,
    SimulationResult,
    Stimulus,
    TraceEntry,
    TrackEvent,
    simulate,
)
from windtunnel.fixes import to_create_definition
from windtunnel.plan import audit, build_scenarios, plan_fixes
from windtunnel.population import PopulationConfig, generate_population
from windtunnel.report import render_report
from windtunnel.rules import finding_to_dict
from windtunnel.snapshot import (
    AccountSnapshot,
    FlowRef,
    ListRef,
    MetricRef,
    SegmentRef,
    load_snapshot,
)
from windtunnel.state import ProfileState

JSON = dict[str, Any]

METRICS = {
    "MV": "Viewed Product",
    "MC": "Added to Cart",
    "MK": "Started Checkout",
    "MO": "Placed Order",
}
LISTS = ("L1", "L2")
WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
# Ordinary zones, one without DST, a half-hour offset, and a half-hour DST shift.
ZONES = (
    "America/New_York",
    "America/Los_Angeles",
    "America/Phoenix",
    "Asia/Kolkata",
    "Australia/Lord_Howe",
)
# An ordinary week, and weeks in which US clocks go forward and back.
STARTS = ("2027-01-04", "2027-03-10", "2027-11-03")
FLOW_CONTROL = {
    "time-delay",
    "target-date",
    "conditional-split",
    "trigger-split",
    "multi-branch-split",
}
CHANNELS = {"send-email": "email", "send-sms": "sms"}


# ---------------------------------------------------------------------------------------
# Random accounts
# ---------------------------------------------------------------------------------------


@dataclass(slots=True)
class Case:
    seed: int
    snapshot: AccountSnapshot
    scenario: Scenario
    config: SimConfig


def _count(
    metric: str, operator: str, value: int, timeframe: JSON, above: int | None = None
) -> JSON:
    """Count a metric's events, or only those with a $value above ``above``."""
    more = {"type": "numeric", "operator": "greater-than", "value": above}
    return {
        "type": "profile-metric",
        "metric_id": metric,
        "measurement": "count",
        "measurement_filter": {"type": "numeric", "operator": operator, "value": value},
        "timeframe_filter": timeframe,
        "metric_filters": None if above is None else [{"property": "$value", "filter": more}],
    }


def _condition(rng: random.Random) -> JSON:
    kind = rng.randrange(6)
    metric = rng.choice(list(METRICS))
    if kind == 0:
        above = 75 if rng.random() < 0.2 else None
        return _count(metric, "equals", 0, {"type": "date", "operator": "flow-start"}, above)
    if kind == 1:
        return _count(
            metric,
            "greater-than-or-equal",
            rng.randint(1, 2),
            {"type": "date", "operator": "alltime"},
        )
    if kind == 2:
        tf = {
            "type": "date",
            "operator": "in-the-last",
            "unit": rng.choice(["hour", "day"]),
            "quantity": rng.randint(1, 5),
        }
        return _count(metric, "equals", 0, tf)
    if kind == 3:
        return {
            "type": "profile-property",
            "property": "properties['tier']",
            "filter": {
                "type": "string",
                "operator": rng.choice(["equals", "not-equals"]),
                "value": rng.choice(["gold", "silver"]),
            },
        }
    if kind == 4:
        return {
            "type": "profile-group-membership",
            "is_member": rng.random() < 0.5,
            "group_ids": [rng.choice(LISTS)],
            "timeframe_filter": None,
        }
    return {
        "type": "profile-marketing-consent",
        "consent": {
            "channel": "email",
            "can_receive_marketing": True,
            "consent_status": {"subscription": "any"},
        },
    }


def _filter(rng: random.Random, make: Callable[[random.Random], JSON] = _condition) -> JSON:
    return {
        "condition_groups": [
            {"conditions": [make(rng) for _ in range(rng.choice([1, 1, 1, 2]))]}
            for _ in range(rng.choice([1, 1, 2]))
        ]
    }


def _trigger_condition(rng: random.Random, metric: str) -> JSON:
    return {
        "type": "metric-property",
        "metric_id": metric,
        "field": "$value",
        "filter": {
            "type": "numeric",
            "operator": rng.choice(["greater-than", "less-than-or-equal"]),
            "value": rng.choice([50, 100]),
        },
    }


def _message(rng: random.Random, name: str, channel: str = "email") -> JSON:
    msg: JSON = {
        "name": name,
        "smart_sending_enabled": rng.random() < 0.75,
        "transactional": rng.random() < 0.08,
        "additional_filters": _filter(rng) if rng.random() < 0.3 else None,
    }
    if channel == "email":
        msg |= {
            "from_email": "shop@example.com",
            "from_label": "Shop",
            "subject_line": name,
            "preview_text": "",
        }
    else:
        msg["body"] = name
    return msg


class _FlowBuilder:
    """Builds one flow as a tree of steps, sometimes re-joining branches."""

    def __init__(self, rng: random.Random, fid: str, metric: str | None) -> None:
        self.rng, self.fid, self.metric = rng, fid, metric
        self.actions: list[JSON] = []

    def _add(self, kind: str, data: JSON | None, links: JSON | None = None) -> JSON:
        action: JSON = {"id": f"{self.fid}-{len(self.actions)}", "type": kind}
        if links is not None:
            action["links"] = links
        action["data"] = data
        self.actions.append(action)
        return action

    def chain(self, length: int, depth: int = 0) -> str | None:
        """Append up to ``length`` steps and return the id of the first one."""
        rng = self.rng
        if length <= 0:
            return None
        kinds = ["time-delay"] * 4 + ["send-email"] * 5
        kinds += ["send-sms", "ab-test", "update-profile", "list-update", "send-webhook"]
        if depth < 2:
            kinds += ["conditional-split"] * 2 + ["multi-branch-split"]
            kinds += ["trigger-split"] if self.metric else []
        kind = rng.choice(kinds)
        if kind.endswith("split"):
            return self._split(kind, length, depth)
        action = self._add(kind, self._data(kind), {"next": None})
        action["links"]["next"] = self.chain(length - 1, depth)
        return str(action["id"])

    def _data(self, kind: str) -> JSON:
        rng = self.rng
        name = f"{self.fid} step {len(self.actions)}"
        status = rng.choices(["live", "draft", "manual"], [0.9, 0.05, 0.05])[0]
        if kind == "time-delay":
            unit = rng.choice(["minutes", "hours", "hours", "days"])
            data: JSON = {
                "unit": unit,
                "value": rng.randint(1, {"minutes": 90, "hours": 30, "days": 3}[unit]),
                "timezone": "profile",
            }
            if unit == "days" and rng.random() < 0.5:
                data["delay_until_time"] = rng.choice(["09:00:00", "17:30:00", "00:00:00"])
            if unit == "days" and rng.random() < 0.3:
                data["delay_until_weekdays"] = rng.sample(WEEKDAYS, rng.randint(1, 6))
            return data
        if kind == "send-email":
            return {"message": _message(rng, name), "status": status}
        if kind == "send-sms":
            return {"message": _message(rng, name, "sms"), "status": status}
        if kind == "ab-test":
            inner = [
                {
                    "id": f"{self.fid}-{len(self.actions)}-{side}",
                    "type": "send-email",
                    "links": {"next": None},
                    "data": {"message": _message(rng, f"{name} {side}"), "status": status},
                }
                for side in ("a", "b")
            ]
            return {
                "status": status,
                "main_action": copy.deepcopy(inner[0]),
                "current_experiment": {
                    "variations": inner,
                    "allocations": {str(v["id"]): 0.5 for v in inner},
                },
            }
        if kind == "update-profile":
            return {
                "status": "live",
                "profile_operations": [
                    {
                        "operator": "create",
                        "property_type": "string",
                        "property_key": "properties['tier']",
                        "property_value": rng.choice(["gold", "silver"]),
                    }
                ],
            }
        if kind == "list-update":
            return {
                "status": "live",
                "name": name,
                "list_id": rng.choice(LISTS),
                "on_execution": rng.random() < 0.7,
            }
        hook = {"url": "https://example.com/hook", "headers": {}, "body": "{}"}
        return {"message": hook, "status": "live"}

    def _split(self, kind: str, length: int, depth: int) -> str:
        rng = self.rng
        # Sometimes both sides lead back to the same steps, as in Klaviyo's flow builder.
        rejoin = self.chain(length // 2, depth + 1) if rng.random() < 0.3 else None

        def side() -> str | None:
            return rejoin or self.chain(rng.randint(0, length - 1), depth + 1)

        if kind == "multi-branch-split":
            branches = [
                {
                    "branch_id": f"b{i}",
                    "name": f"b{i}",
                    "branch_filter": _filter(rng) if i < 2 else None,
                    "is_else": i == 2,
                    "order": i,
                    "links": {"next": side()},
                }
                for i in range(3)
            ]
            return str(self._add(kind, {"name": "split", "branches": branches})["id"])
        if kind == "trigger-split":
            metric = str(self.metric)
            data = {
                "trigger_id": metric,
                "trigger_type": "metric",
                "trigger_filter": _filter(rng, lambda r: _trigger_condition(r, metric)),
            }
        else:
            data = {"profile_filter": _filter(rng)}
        links = {"next_if_true": side(), "next_if_false": side()}
        return str(self._add(kind, data, links)["id"])


def random_flow(rng: random.Random, fid: str) -> FlowRef:
    kind = rng.choices(["metric", "list", "segment", "date"], [0.7, 0.15, 0.08, 0.07])[0]
    metric = rng.choice(list(METRICS)) if kind == "metric" else None
    build = _FlowBuilder(rng, fid, metric)
    first = build.chain(rng.randint(1, 8))
    trigger: JSON
    if kind == "metric":
        has_filter = rng.random() < 0.2
        trigger = {
            "type": "metric",
            "id": metric,
            "trigger_filter": _filter(rng, lambda r: _trigger_condition(r, str(metric)))
            if has_filter
            else None,
        }
    elif kind == "date":
        target = {"timezone": "profile", "target_time": "09:00:00", "target_days": list(WEEKDAYS)}
        anchor = build._add("target-date", target, {"next": first})
        first = str(anchor["id"])
        trigger = {
            "type": "date",
            "date_field_type": "profile-property",
            "date_profile_property": "properties['birthday']",
            "timedelta_value_before_date": rng.choice([0, 1]),
            "timedelta_unit_before_date": "days",
            "recurrence_frequency": rng.choice(["annually", "monthly", "weekly"]),
            "trigger_time": "09:00:00",
            "timezone": "profile",
            "trigger_days": list(WEEKDAYS),
        }
    else:
        trigger = {"type": kind, "id": rng.choice(LISTS) if kind == "list" else "S1"}
    reentry = rng.choice(
        [
            None,
            {"unit": "alltime", "duration": 1},
            {"unit": "alltime", "duration": 0},
            {"unit": "day", "duration": 1},
            {"unit": "hour", "duration": 6},
        ]
    )
    definition: JSON = {
        "triggers": [trigger],
        "profile_filter": _filter(rng) if rng.random() < 0.4 else None,
        "actions": build.actions,
        "entry_action_id": first,
        "reentry_criteria": reentry,
    }
    status = rng.choices(["live", "draft"], [0.9, 0.1])[0]
    return FlowRef(id=fid, name=f"Flow {fid}", status=status, definition=definition)


def random_case(seed: int, *, flows: int | None = None, profiles: int = 8, days: int = 12) -> Case:
    rng = random.Random(seed)
    zone = ZoneInfo("America/New_York")
    start = int(datetime.fromisoformat(rng.choice(STARTS)).replace(tzinfo=zone).timestamp())
    snapshot = AccountSnapshot(
        account_name=f"stress {seed}",
        metrics=[MetricRef(id=k, name=v) for k, v in METRICS.items()],
        lists=[ListRef(id=i, name=i) for i in LISTS],
        segments=[
            SegmentRef(
                id="S1",
                name="Recent buyers",
                definition={
                    "condition_groups": [
                        {
                            "conditions": [
                                _count(
                                    "MO",
                                    "greater-than-or-equal",
                                    1,
                                    {
                                        "type": "date",
                                        "operator": "in-the-last",
                                        "unit": "day",
                                        "quantity": 2,
                                    },
                                )
                            ]
                        }
                    ]
                },
            )
        ],
        flows=[random_flow(rng, f"F{i}") for i in range(flows or rng.randint(1, 6))],
    )
    people: list[ProfileState] = []
    stimuli: list[Stimulus] = []
    for i in range(profiles):
        pid = f"p{i}"
        person = ProfileState(
            id=pid,
            email=None if rng.random() < 0.05 else f"{pid}@example.com",
            timezone=rng.choice(ZONES),
            email_consent=rng.choice(
                ["subscribed", "subscribed", "never_subscribed", "unsubscribed", "suppressed"]
            ),
        )
        if rng.random() < 0.5:
            person.phone_number, person.sms_consent = "+12125550100", "subscribed"
        if rng.random() < 0.5:
            person.properties["birthday"] = (
                f"1990-{rng.randint(1, 12):02d}-{rng.randint(1, 28):02d}"
            )
        if rng.random() < 0.5:
            person.properties["tier"] = rng.choice(["gold", "silver", 3, None])
        people.append(person)
        # Bursts on whole hours, so that events and due steps often fall on the same second.
        times: set[int] = set()
        for _ in range(rng.randint(1, 4)):
            burst = start + rng.randrange(days * 24) * 3600
            times |= {burst + rng.randrange(6) * rng.choice([1, 60, 3600]) for _ in range(5)}
        for t in sorted(times):
            stimuli.append(_stimulus(rng, t, pid))
    stimuli.sort(key=lambda s: s.time)
    windows = {"email": rng.choice([0.0, 1.0, 16.0, 16.0, 48.0]), "sms": 24.0, "push": 24.0}
    config = SimConfig(start=start, days=days, smart_sending_hours=windows)
    return Case(seed, snapshot, Scenario(people, stimuli), config)


def _stimulus(rng: random.Random, t: int, pid: str) -> Stimulus:
    x = rng.random()
    if x < 0.12:
        return AddToList(t, pid, rng.choice(LISTS))
    if x < 0.17:
        return SetProperty(t, pid, "tier", rng.choice(["gold", "silver"]))
    if x < 0.22:
        return SetConsent(t, pid, "email", rng.choice(["subscribed", "unsubscribed"]))
    metric = rng.choices(list(METRICS), [4, 3, 2, 1])[0]
    return TrackEvent(t, pid, metric, {"$value": rng.choice([10, 50, 75, 100, 250])})


# ---------------------------------------------------------------------------------------
# Independent checker
# ---------------------------------------------------------------------------------------


class Mismatch(AssertionError):
    """The simulator and the checker disagree."""


@dataclass(slots=True)
class _Run:
    flow: FlowRef
    entered: int
    event: TrackEvent | None
    next: str | None
    due: int


@dataclass(slots=True)
class _Person:
    """What the checker believes about one profile, rebuilt from the scenario and the JSON."""

    base: ProfileState
    email_consent: str
    tier: Any
    lists: set[str]
    events: list[TrackEvent] = field(default_factory=list)
    sent: list[tuple[int, str]] = field(default_factory=list)  # non-transactional (time, channel)
    entries: dict[str, int] = field(default_factory=dict)  # flow -> last entry
    runs: dict[int, _Run] = field(default_factory=dict)

    def reachable(self, channel: str) -> bool:
        if channel == "email":
            ok = self.email_consent in ("subscribed", "never_subscribed")
            return ok and self.base.email is not None
        return self.base.sms_consent == "subscribed" and self.base.phone_number is not None

    def holds(self, c: JSON, now: int, run: _Run | None) -> bool:
        kind = c["type"]
        if kind == "profile-metric":
            tf = c["timeframe_filter"]
            since = -(10**12)
            if tf["operator"] == "flow-start":
                since = (run.entered if run else now) + 1  # the event that started it is out
            elif tf["operator"] == "in-the-last":
                since = now - tf["quantity"] * {"hour": 3600, "day": 86400}[tf["unit"]]
            above = [f["filter"]["value"] for f in c.get("metric_filters") or []]
            n = sum(
                e.metric_id == c["metric_id"]
                and since <= e.time <= now
                and all(e.properties["$value"] > a for a in above)
                for e in self.events
            )
            want = c["measurement_filter"]
            target = int(want["value"])
            return n == target if want["operator"] == "equals" else n >= target
        if kind == "profile-property":
            same = self.tier is not None and str(self.tier) == str(c["filter"]["value"])
            return same if c["filter"]["operator"] == "equals" else not same
        if kind == "profile-group-membership":
            return bool(self.lists & set(c["group_ids"])) == bool(c["is_member"])
        if kind == "profile-marketing-consent":
            return self.reachable("email")
        if kind == "metric-property":
            assert run and run.event
            value, bound = run.event.properties["$value"], c["filter"]["value"]
            return bool(
                value > bound if c["filter"]["operator"] == "greater-than" else value <= bound
            )
        raise AssertionError(f"checker does not know {kind}")

    def passes(self, flt: JSON | None, now: int, run: _Run | None) -> bool:
        if not flt:
            return True
        return all(
            any(self.holds(c, now, run) for c in group["conditions"])
            for group in flt["condition_groups"]
        )


def _expected_resume(now: int, data: JSON, zone: str) -> set[int]:
    """When a delay may end. More than one answer only if a clock change makes it ambiguous."""
    tz = ZoneInfo(zone)
    if data["unit"] != "days":
        return {now + data["value"] * {"minutes": 60, "hours": 3600}[data["unit"]]}
    local = datetime.fromtimestamp(now, tz)
    day = local.date() + timedelta(days=data["value"])
    clock = local.time().replace(fold=0)
    if until := data.get("delay_until_time"):
        clock = datetime.strptime(until, "%H:%M:%S").time()
    if allowed := data.get("delay_until_weekdays"):
        while WEEKDAYS[day.weekday()] not in allowed:
            day += timedelta(days=1)
    wall = datetime.combine(day, clock)
    # A time that a clock change skips or repeats has two readings; either is acceptable.
    return {int(wall.replace(tzinfo=tz, fold=f).timestamp()) for f in (0, 1)}


def _inner(action: JSON) -> tuple[str, JSON]:
    """(channel, message) of a send step; an A/B test counts as its main action."""
    if action["type"] == "ab-test":
        action = action["data"]["main_action"]
    return CHANNELS[action["type"]], action["data"]["message"]


def check_replay(case: Case, result: SimulationResult) -> Counter[str]:
    """Recompute every profile's trace. Raises Mismatch; returns counts of what was checked."""
    done: Counter[str] = Counter()
    by_profile: dict[str, list[TraceEntry]] = {p.id: [] for p in case.scenario.profiles}
    for entry in result.trace:
        by_profile[entry.profile_id].append(entry)
    for base in case.scenario.profiles:
        _check_profile(case, base, by_profile[base.id], done)
    sends = sum(t.kind == "send" for t in result.trace)
    if len(result.deliveries) != sends:
        raise Mismatch(f"{len(result.deliveries)} deliveries but {sends} sends in the trace")
    return done


def _check_profile(
    case: Case, base: ProfileState, trace: list[TraceEntry], done: Counter[str]
) -> None:
    end = case.config.end
    flows = {f.id: f for f in case.snapshot.flows if f.status == "live"}
    actions = {f.id: {a["id"]: a for a in f.definition["actions"]} for f in flows.values()}
    me = _Person(base, base.email_consent, base.properties.get("tier"), set())
    todo = deque(s for s in case.scenario.stimuli if _pid(s) == base.id and s.time < end)
    expected: deque[tuple[str, TrackEvent | None]] = deque()  # flows that must now react

    def fail(entry: TraceEntry | None, why: str) -> Mismatch:
        return Mismatch(f"seed {case.seed}, {base.id}, {entry}: {why}")

    def join(list_id: str) -> None:
        if list_id in me.lists:
            return
        me.lists.add(list_id)
        for f in flows.values():
            trig = f.definition["triggers"][0]
            if trig["type"] == "list" and trig["id"] == list_id:
                expected.append((f.id, None))

    def apply(s: Stimulus) -> None:
        if isinstance(s, TrackEvent):
            me.events.append(s)
            for f in flows.values():
                trig = f.definition["triggers"][0]
                if trig["type"] == "metric" and trig["id"] == s.metric_id:
                    expected.append((f.id, s))
        elif isinstance(s, AddToList):
            join(s.list_id)
        elif isinstance(s, SetProperty):
            me.tier = s.value
        elif isinstance(s, SetConsent):
            me.email_consent = s.status

    for t in trace:
        while todo and todo[0].time <= t.time:
            if expected:
                raise fail(t, f"{expected[0][0]} never reacted to its trigger")
            apply(todo.popleft())
        if t.kind in ("segment-join", "segment-leave"):
            continue
        if t.kind in ("enter", "entry-blocked"):
            assert t.flow_id
            flow = flows[t.flow_id]
            event = None
            if flow.definition["triggers"][0]["type"] in ("metric", "list"):
                if not expected or expected[0][0] != flow.id:
                    raise fail(t, "entered or was blocked without its trigger")
                event = expected.popleft()[1]
            _check_entry(me, flow, event, t, fail)
            done[t.kind] += 1
            continue
        if expected:
            raise fail(t, f"{expected[0][0]} never reacted to its trigger")
        if t.run_id is None:
            raise fail(t, "step without a run")
        run = me.runs[t.run_id]
        if t.time != run.due and t.kind != "complete":
            raise fail(t, f"step was due at {run.due}")
        if t.kind == "complete":
            if run.next is not None:
                raise fail(t, f"completed although step {run.next} was still to come")
            del me.runs[t.run_id]
            done["complete"] += 1
            continue
        if t.action_id != run.next or t.action_id is None:
            raise fail(t, f"expected step {run.next}")
        action = actions[run.flow.id][t.action_id]
        joined = _check_step(case.config, me, run, action, t, fail)
        done[action["type"]] += 1
        done[t.kind] += 1
        if joined:
            join(joined)
    for s in todo:
        apply(s)
    if expected:
        raise fail(None, f"{expected[0][0]} never reacted to its trigger")
    for run in me.runs.values():
        if run.due < end:
            raise fail(None, f"{run.flow.id} stopped before step {run.next}, due {run.due}")


def _pid(s: Stimulus) -> str:
    return str(getattr(s, "profile_id", ""))


Fail = Callable[[TraceEntry | None, str], Mismatch]


def _check_entry(
    me: _Person, flow: FlowRef, event: TrackEvent | None, t: TraceEntry, fail: Fail
) -> None:
    d = flow.definition
    now, last, again = t.time, me.entries.get(flow.id), d["reentry_criteria"]
    blocked = None
    run = _Run(flow, now, event, d["entry_action_id"], now)
    if last is not None and again:
        if again["unit"] == "alltime":
            blocked = "re-entry criteria" if again["duration"] else None
        elif now - last < again["duration"] * {"hour": 3600, "day": 86400}[again["unit"]]:
            blocked = "re-entry criteria"
    elif last is not None and d["triggers"][0]["type"] in ("list", "segment"):
        blocked = "re-entry criteria"  # Klaviyo's default for these: one entry ever
    if blocked is None and not me.passes(d["triggers"][0].get("trigger_filter"), now, run):
        blocked = "trigger filter"
    if blocked is None and not me.passes(d["profile_filter"], now, run):
        blocked = "flow filter"
    if (t.kind == "entry-blocked") != (blocked is not None) or (blocked and t.detail != blocked):
        raise fail(t, f"checker says: {blocked or 'enters'}")
    if blocked is None:
        assert t.run_id is not None
        me.entries[flow.id] = now
        me.runs[t.run_id] = run


def _check_step(
    config: SimConfig, me: _Person, run: _Run, action: JSON, t: TraceEntry, fail: Fail
) -> str | None:
    """Check one step and advance the run. Returns a list id the step added the profile to."""
    kind, data, now = action["type"], action["data"], t.time
    links = action.get("links") or {}
    run.next, run.due = links.get("next"), now
    is_message = kind in CHANNELS or kind == "ab-test"
    gate = kind in FLOW_CONTROL or me.passes(run.flow.definition["profile_filter"], now, run)

    if is_message:
        channel, msg = _inner(action)
        exempt = channel == "email" and msg["transactional"]
        hours = config.smart_sending_hours[channel]
        recent = hours and any(c == channel and now - s <= hours * 3600 for s, c in me.sent)
        reason = None
        if not gate:
            unreachable = data["status"] == "live" and not exempt and not me.reachable(channel)
            reason = "no marketing consent" if unreachable else "flow filter"
        elif data["status"] != "live":
            reason = f"message status is {data['status']}"
        elif not exempt and not me.reachable(channel):
            reason = "no marketing consent"
        elif not me.passes(msg["additional_filters"], now, run):
            reason = "message filter"
        elif msg["smart_sending_enabled"] and not msg["transactional"] and recent:
            reason = "Smart Sending"
        if t.kind != ("skip-send" if reason else "send"):
            raise fail(t, f"checker says: {reason or 'send'}")
        if reason and not t.detail.endswith(f": {reason}"):
            raise fail(t, f"checker says the reason is: {reason}")
        if not reason and not msg["transactional"]:
            me.sent.append((now, channel))
        return None
    if not gate:
        if t.kind != "skip-action":
            raise fail(t, "flow filter should have skipped this step")
        return None
    if t.kind == "skip-action":
        raise fail(t, "skipped although the flow filter passes")
    if kind == "time-delay":
        ends = _expected_resume(now, data, me.base.timezone)
        run.due = _resume_shown(t, ends, me.base.timezone, fail)
    elif kind == "target-date":
        # Starts on the day itself or the day before; the anchor is 09:00 on the day.
        before = run.flow.definition["triggers"][0]["timedelta_value_before_date"]
        local = datetime.fromtimestamp(run.entered, ZoneInfo(me.base.timezone))
        target = (local + timedelta(days=before)).replace(hour=9, minute=0, second=0)
        run.due = max(now, int(target.timestamp()))
    elif kind in ("conditional-split", "trigger-split"):
        yes = me.passes(data.get("profile_filter") or data.get("trigger_filter"), now, run)
        run.next = links["next_if_true" if yes else "next_if_false"]
        if not t.detail.endswith("yes" if yes else "no"):
            raise fail(t, f"checker takes the {'yes' if yes else 'no'} side")
    elif kind == "multi-branch-split":
        branch = next(
            b for b in data["branches"] if b["is_else"] or me.passes(b["branch_filter"], now, run)
        )
        run.next = branch["links"]["next"]
        if not t.detail.endswith(branch["branch_id"]):
            raise fail(t, f"checker takes branch {branch['branch_id']}")
    elif kind == "update-profile":
        me.tier = data["profile_operations"][0]["property_value"]
    elif kind == "list-update":
        if data["on_execution"]:
            return str(data["list_id"])
        me.lists.discard(data["list_id"])
    return None


def _resume_shown(t: TraceEntry, ends: set[int], zone: str, fail: Fail) -> int:
    """Pick the acceptable end time that the trace shows (minutes are all it prints)."""
    for end in sorted(ends):
        if f"{datetime.fromtimestamp(end, ZoneInfo(zone)):%a %b %d %H:%M %Z}" in t.detail:
            return end
    raise fail(t, f"checker says the delay ends at {sorted(ends)}")


# ---------------------------------------------------------------------------------------
# Checks on one account
# ---------------------------------------------------------------------------------------


def check_valid(case: Case) -> Counter[str]:
    """Every check on a valid account."""
    first = simulate(case.snapshot, case.scenario, case.config)
    done = check_replay(case, first)
    if not first.is_exact:
        raise Mismatch(f"seed {case.seed}: a modelled account is inexact: {first.unknown_features}")

    again = simulate(case.snapshot, case.scenario, case.config)
    if again.trace != first.trace or again.deliveries != first.deliveries:
        raise Mismatch(f"seed {case.seed}: two identical runs differ")

    # Profiles do not influence each other: half of them alone get exactly the same messages.
    half = {p.id for p in case.scenario.profiles[::2]}
    alone = simulate(
        case.snapshot,
        Scenario(
            [p for p in case.scenario.profiles if p.id in half],
            [s for s in case.scenario.stimuli if _pid(s) in half],
        ),
        case.config,
    )
    if alone.deliveries != [d for d in first.deliveries if d.profile_id in half]:
        raise Mismatch(f"seed {case.seed}: other profiles changed what someone received")

    _check_fix_plan(case)
    for f in case.snapshot.flows:
        _check_copy(case.seed, f)
    done["accounts"] += 1
    return done


def _check_fix_plan(case: Case) -> None:
    policy = Policy()
    plan = plan_fixes(case.snapshot, case.scenario, case.config, policy, max_rounds=10)
    fixed = audit(plan.fixed_snapshot, case.scenario, case.config, policy)
    left = [f.rule for f in fixed.findings if f.fixes and f.rule in ("WT002", "WT004", "WT005")]
    if left or fixed.metrics.high_intent_suppressions or fixed.metrics.post_conversion:
        raise Mismatch(
            f"seed {case.seed}: after the fix plan {left} remain, with "
            f"{len(fixed.metrics.high_intent_suppressions)} blocked high-intent messages and "
            f"{len(fixed.metrics.post_conversion)} late reminders"
        )
    # The fixed account still has to agree with the checker.
    check_replay(Case(case.seed, plan.fixed_snapshot, case.scenario, case.config), fixed.result)
    for old, new in zip(case.snapshot.flows, plan.fixed_snapshot.flows, strict=True):
        if _without_editable(old.definition) != _without_editable(new.definition):
            raise Mismatch(f"seed {case.seed}: a fix changed more than a message setting")
    render_report(fixed)


def _without_editable(value: Any) -> Any:
    editable = {"additional_filters", "smart_sending_enabled", "transactional"}
    if isinstance(value, dict):
        return {k: _without_editable(v) for k, v in value.items() if k not in editable}
    if isinstance(value, list):
        return [_without_editable(v) for v in value]
    return value


def _check_copy(seed: int, flow: FlowRef) -> None:
    copied = to_create_definition(flow.definition)
    ids = {a["temporary_id"] for a in copied["actions"]}
    if '"live"' in json.dumps(copied) or '"manual"' in json.dumps(copied):
        raise Mismatch(f"seed {seed}: a draft copy of {flow.id} could send")
    targets = [copied["entry_action_id"]]
    for a in copied["actions"]:
        targets += list((a.get("links") or {}).values())
        targets += [b["links"]["next"] for b in a["data"].get("branches") or []]
    if not {x for x in targets if x is not None} <= ids:
        raise Mismatch(f"seed {seed}: a draft copy of {flow.id} links outside itself")


# ---------------------------------------------------------------------------------------
# Broken accounts
# ---------------------------------------------------------------------------------------

JUNK: tuple[Any, ...] = (
    None,
    "",
    "banana",
    "(",  # an invalid regular expression
    -1,
    0,
    10**30,
    1.5,
    True,
    [],
    {},
    [None],
    ["x"],
    {"x": 1},
)


def _places(node: Any, path: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
    items: list[tuple[Any, Any]] = []
    if isinstance(node, dict):
        items = list(node.items())
    elif isinstance(node, list):
        items = list(enumerate(node))
    out = [(*path, k) for k, _ in items]
    for k, v in items:
        out += _places(v, (*path, k))
    return out


def damage(rng: random.Random, definition: JSON) -> tuple[JSON, str]:
    """Return a damaged copy of a flow definition and a description of the damage."""
    broken = copy.deepcopy(definition)
    place = rng.choice(_places(broken))
    parent: Any = broken
    for key in place[:-1]:
        parent = parent[key]
    where = ".".join(map(str, place))
    how = rng.randrange(4)
    if how == 0:
        del parent[place[-1]]
        return broken, f"deleted {where}"
    if how == 1 and len(broken["actions"]) > 1:
        a, b = rng.choice(broken["actions"]), rng.choice(broken["actions"])
        a["links"] = {"next": b["id"]}
        return broken, f"linked {a['id']} to {b['id']}"
    junk = copy.deepcopy(rng.choice(JUNK))
    parent[place[-1]] = junk
    return broken, f"set {where} to {junk!r}"


def check_broken(case: Case) -> Counter[str]:
    """Damage each flow in turn; the whole audit must still finish."""
    rng = random.Random(case.seed)
    done: Counter[str] = Counter()
    for index in range(len(case.snapshot.flows)):
        flows = list(case.snapshot.flows)
        damaged, what = damage(rng, flows[index].definition)
        flows[index] = flows[index].model_copy(update={"definition": damaged, "status": "live"})
        snapshot = case.snapshot.model_copy(update={"flows": flows})
        try:
            found = audit(snapshot, case.scenario, case.config, Policy())
            json.dumps([finding_to_dict(f) for f in found.findings])
            render_report(found)
            plan = plan_fixes(snapshot, case.scenario, case.config, Policy())
            for fix in plan.applied:
                fixed = next(f for f in plan.fixed_snapshot.flows if f.id == fix.op.flow_id)
                if definition_problem(fixed.definition) is None:  # otherwise it must refuse
                    to_create_definition(fixed.definition)
            generate_population(snapshot, case.config.start, 3, PopulationConfig(size=2, seed=1))
        except Exception as exc:
            where = traceback.extract_tb(exc.__traceback__)[-1]
            raise Mismatch(
                f"seed {case.seed}, flow {index}, {what}: crashed with "
                f"{type(exc).__name__}: {exc} ({where.name}:{where.lineno})"
            ) from exc
        flagged = any(f.rule in ("WT001", "WT007") for f in found.findings)
        done["damaged flows"] += 1
        done["damage reported" if flagged else "damage harmless or unreported"] += 1
    return done


# ---------------------------------------------------------------------------------------
# Scale
# ---------------------------------------------------------------------------------------


def long_flow(steps: int) -> Case:
    """One profile going through a single flow of ``steps`` steps."""
    case = random_case(0, flows=1, profiles=1)
    kinds = (
        {"type": "time-delay", "data": {"unit": "minutes", "value": 1, "timezone": "profile"}},
        {"type": "send-email", "data": {"message": _message(random.Random(1), "hi")}},
    )
    actions: list[JSON] = []
    for i in range(steps):
        link = {"next": str(i + 1) if i + 1 < steps else None}
        actions.append({"id": str(i), "links": link, **copy.deepcopy(kinds[i % 2])})
        if actions[-1]["type"] == "send-email":
            actions[-1]["data"]["status"] = "live"
    definition = {
        "triggers": [{"type": "metric", "id": "MV", "trigger_filter": None}],
        "profile_filter": None,
        "actions": actions,
        "entry_action_id": "0",
        "reentry_criteria": None,
    }
    flow = FlowRef(id="LONG", name="Long flow", status="live", definition=definition)
    person = ProfileState(id="p0", email="p0@example.com")
    start = case.config.start
    config = SimConfig(start=start, days=12, max_steps_per_run=steps + 1)
    event = TrackEvent(start + 60, "p0", "MV", {"$value": 10})
    snapshot = case.snapshot.model_copy(update={"flows": [flow]})
    return Case(0, snapshot, Scenario([person], [event]), config)


def busy_profile(events: int) -> Case:
    """One profile with ``events`` events, as from a bot or a shared address."""
    case = random_case(3, flows=6, profiles=1)
    rng = random.Random(3)
    times = sorted(rng.sample(range(case.config.start, case.config.end), events))
    stimuli = [_stimulus(rng, t, "p0") for t in times]
    return Case(3, case.snapshot, Scenario(case.scenario.profiles, stimuli), case.config)


def check_scale() -> bool:
    """Time and check large inputs. Prints one line each; returns False if any fails."""

    def demo(profiles: int) -> None:
        snapshot = load_snapshot(DEMO_SNAPSHOT)
        start = random_case(0).config.start
        scenario = build_scenarios(snapshot, start, 30, profiles, [1])[0]
        render_report(audit(snapshot, scenario, SimConfig(start=start, days=30), Policy()))

    def replay(case: Case) -> None:
        check_replay(case, simulate(case.snapshot, case.scenario, case.config))
        audit(case.snapshot, case.scenario, case.config, Policy())

    jobs: list[tuple[str, Callable[[], None]]] = [
        ("one flow with 5,000 steps", lambda: replay(long_flow(5000))),
        ("one profile with 5,000 events", lambda: replay(busy_profile(5000))),
        ("100 flows, 200 profiles", lambda: replay(random_case(7, flows=100, profiles=200))),
        ("20 flows, 2,000 profiles", lambda: replay(random_case(8, flows=20, profiles=2000))),
        ("demo account, 20,000 profiles", lambda: demo(20_000)),
    ]
    ok = True
    for name, job in jobs:
        began = time.perf_counter()
        try:
            job()
            verdict = "ok"
        except Exception as exc:
            ok, verdict = False, f"FAIL {type(exc).__name__}: {str(exc)[:300]}"
        print(f"  {name}: {verdict}, {time.perf_counter() - began:.1f} s", flush=True)
    return ok


# ---------------------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------------------

CHECKS: Mapping[str, Callable[[Case], Counter[str]]] = {
    "valid": check_valid,
    "broken": check_broken,
}


CASE_SECONDS = 20  # a case normally takes well under a second


def _too_slow(*_: Any) -> None:
    raise Mismatch(f"still running after {CASE_SECONDS} s")


def run_seeds(part: str, seeds: range) -> tuple[Counter[str], list[str]]:
    signal.signal(signal.SIGALRM, _too_slow)
    done: Counter[str] = Counter()
    failures: list[str] = []
    for seed in seeds:
        signal.alarm(CASE_SECONDS)
        try:
            done += CHECKS[part](random_case(seed))
        except Exception as exc:
            text = str(exc) if isinstance(exc, Mismatch) else traceback.format_exc(limit=-3)
            failures.append(text if f"seed {seed}" in text else f"seed {seed}: {text}")
        finally:
            signal.alarm(0)
    return done, failures


def run_parallel(
    part: str, accounts: int, first: int, workers: int
) -> tuple[Counter[str], list[str]]:
    size = max(1, accounts // (workers * 8))
    chunks = [
        range(s, min(s + size, first + accounts)) for s in range(first, first + accounts, size)
    ]
    done: Counter[str] = Counter()
    failures: list[str] = []
    with ProcessPoolExecutor(workers) as pool:
        for counts, bad in pool.map(run_seeds, [part] * len(chunks), chunks):
            done += counts
            failures += bad
    return done, failures


def main() -> int:
    parser = argparse.ArgumentParser(description="Stress-test the simulator.")
    parser.add_argument("--accounts", type=int, default=500, help="random accounts per part")
    parser.add_argument("--first-seed", type=int, default=0)
    parser.add_argument("--part", choices=[*CHECKS, "scale", "all"], default="all")
    parser.add_argument("--workers", type=int, default=os.cpu_count() or 1)
    parser.add_argument("--show", type=int, default=10, help="failures to print")
    args = parser.parse_args()
    bad = 0
    for part in CHECKS if args.part == "all" else [p for p in CHECKS if p == args.part]:
        began = time.perf_counter()
        done, failures = run_parallel(part, args.accounts, args.first_seed, args.workers)
        took = time.perf_counter() - began
        print(f"{part}: {args.accounts} accounts, {len(failures)} failures, {took:.0f} s")
        print("  " + ", ".join(f"{k} {n:,}" for k, n in sorted(done.items())))
        for line in failures[: args.show]:
            print(f"  FAIL {line}")
        bad += len(failures)
    if args.part in ("scale", "all"):
        print("scale:")
        bad += not check_scale()
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())

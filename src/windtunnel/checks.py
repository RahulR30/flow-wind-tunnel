"""Shape checks for raw Klaviyo JSON.

Klaviyo's own data follows its schema, but a snapshot can also be edited by hand, proposed by an
agent, or come from a newer API revision. These checks say *what* is unreadable, so the rest of
the account can still be simulated and the problem is reported instead of crashing or guessed at.
Valid definitions must always pass: ``tests/test_stress.py`` checks that against the spec.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from zoneinfo import ZoneInfo

DELAY_UNIT_SECONDS = {"minutes": 60, "hours": 3600, "days": 86400}
WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
_MAX_DELAY_DAYS = 3650  # far beyond any simulation, and safely inside Python's date range
_MESSAGE_TYPES = ("send-email", "send-sms", "send-push-notification", "send-whatsapp")


def parse_clock(value: Any) -> tuple[int, int, int]:
    """Parse "HH:MM" or "HH:MM:SS" (an optional fractional/offset suffix is ignored)."""
    parts = [int(x[:2]) for x in str(value).split(":")[:3]]
    hh, mm, ss = [*parts, 0, 0, 0][:3]
    return hh, mm, ss


def filter_groups(flt: Any) -> list[list[Mapping[str, Any]]] | None:
    """The conditions of a filter, group by group. ``None`` if it does not have that shape."""
    if flt is None:
        return []
    groups = flt.get("condition_groups") if isinstance(flt, Mapping) else None
    if not isinstance(groups, list):
        return None
    out: list[list[Mapping[str, Any]]] = []
    for group in groups:
        conditions = group.get("conditions") if isinstance(group, Mapping) else None
        if not isinstance(conditions, list) or not all(isinstance(c, Mapping) for c in conditions):
            return None
        out.append(conditions)
    return out


def _is_int(value: Any, low: int, high: int) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and low <= value <= high


def _is_zone(value: Any) -> bool:
    if value is None or value == "profile":
        return True
    try:
        ZoneInfo(value)
    except (TypeError, ValueError, OSError, KeyError):  # ZoneInfoNotFoundError is a KeyError
        return False
    return True


def _is_clock(value: Any) -> bool:
    if value is None:
        return True
    try:
        hh, mm, ss = parse_clock(value)
    except ValueError:
        return False
    return isinstance(value, str) and hh in range(24) and mm in range(60) and ss in range(60)


def _are_weekdays(value: Any) -> bool:
    return value is None or (
        isinstance(value, list) and all(isinstance(d, str) and d.lower() in WEEKDAYS for d in value)
    )


def _message_problem(data: Mapping[str, Any]) -> str | None:
    message = data.get("message")
    if not isinstance(message, Mapping):
        return "it has no readable message"
    for key in ("smart_sending_enabled", "transactional"):
        if not isinstance(message.get(key), bool | None):
            return f"{key} is not true or false"
    if filter_groups(message.get("additional_filters")) is None:
        return "its message filter is unreadable"
    return None


def action_problem(raw: Mapping[str, Any]) -> str | None:
    """Why this step cannot be simulated, or ``None``."""
    kind = raw.get("type")
    links, data = raw.get("links"), raw.get("data")
    if not isinstance(links, Mapping | None):
        return "its links are unreadable"
    if data is None:
        data = {}
    if not isinstance(data, Mapping):
        return "its settings are unreadable"
    if data.get("status") not in ("disabled", "draft", "live", "manual", None):
        return f"unknown status {data['status']!r:.40}"
    if kind in _MESSAGE_TYPES:
        return _message_problem(data)
    if kind == "ab-test":
        main = data.get("main_action")
        if not isinstance(main, Mapping) or main.get("type") not in _MESSAGE_TYPES:
            return "it has no readable main message"
        inner = main.get("data")
        problem = _message_problem(inner) if isinstance(inner, Mapping) else "it has no settings"
        experiment = data.get("current_experiment")
        variations = experiment.get("variations") if isinstance(experiment, Mapping) else None
        if problem is None and not isinstance(experiment, Mapping | None):
            problem = "its experiment is unreadable"
        if problem is None and not isinstance(variations, list | None):
            problem = "its variations are unreadable"
        for v in variations or [] if problem is None else []:
            inner = v.get("data") if isinstance(v, Mapping) else None
            problem = problem or (
                _message_problem(inner)
                if isinstance(inner, Mapping)
                else "a variation is unreadable"
            )
        return problem
    if kind == "time-delay":
        unit, value = data.get("unit") or "days", data.get("value")
        if unit not in tuple(DELAY_UNIT_SECONDS):
            return f"unknown delay unit {unit!r}"
        limit = _MAX_DELAY_DAYS * 86400 // DELAY_UNIT_SECONDS[unit]
        if not _is_int(value, 0, limit):  # required by the schema: no length is not "no wait"
            return f"delay length {value!r:.40} is not usable"
        if not _is_clock(data.get("delay_until_time")):
            return "its delay_until_time is not a time of day"
        if not _are_weekdays(data.get("delay_until_weekdays")):
            return "its delay_until_weekdays are not weekdays"
        return None if _is_zone(data.get("timezone")) else "its timezone is unknown"
    if kind == "target-date":
        if not _is_clock(data.get("target_time")):
            return "its target_time is not a time of day"
        if not _are_weekdays(data.get("target_days")):
            return "its target_days are not weekdays"
        return None if _is_zone(data.get("timezone")) else "its timezone is unknown"
    if kind in ("conditional-split", "trigger-split"):
        key = "profile_filter" if kind == "conditional-split" else "trigger_filter"
        return "its condition is unreadable" if filter_groups(data.get(key)) is None else None
    if kind == "multi-branch-split":
        branches = data.get("branches")
        if not isinstance(branches, list) or not all(isinstance(b, Mapping) for b in branches):
            return "its branches are unreadable"
        for b in branches:
            if not isinstance(b.get("links"), Mapping | None):
                return "a branch's links are unreadable"
            if b.get("order") is not None and not _is_int(b["order"], 0, 10**6):
                return "a branch's order is not a number"
            if filter_groups(b.get("branch_filter")) is None:
                return "a branch's condition is unreadable"
        return None
    if kind == "update-profile":
        ops = data.get("profile_operations")
        if ops is not None and not (
            isinstance(ops, list)
            and all(isinstance(o, Mapping) and isinstance(o.get("property_key"), str) for o in ops)
        ):
            return "its profile updates are unreadable"
    return None


def _trigger_problem(raw: Any) -> str | None:
    if not isinstance(raw, Mapping):
        return "the trigger is unreadable"
    kind = raw.get("type")
    if kind == "metric" and filter_groups(raw.get("trigger_filter")) is None:
        return "the trigger filter is unreadable"
    if kind in ("metric", "list", "segment") and not isinstance(raw.get("id"), str | int):
        return "the trigger has no id"
    if kind != "date" or raw.get("date_field_type") != "profile-property":
        return None
    offset = raw.get("timedelta_value_before_date")
    if offset is not None and not _is_int(offset, 0, _MAX_DELAY_DAYS):
        return "the date trigger's offset is not usable"
    if raw.get("timedelta_unit_before_date") not in ("days", "weeks", "months", None):
        return "the date trigger's offset unit is unknown"
    if raw.get("recurrence_frequency") not in ("annually", "monthly", "weekly", "never", None):
        return "the date trigger's recurrence is unknown"
    if not isinstance(raw.get("date_profile_property"), str):
        return "the date trigger has no date property"
    if not _is_clock(raw.get("trigger_time")):
        return "the date trigger's time is not a time of day"
    if not _are_weekdays(raw.get("trigger_days")):
        return "the date trigger's days are not weekdays"
    return None if _is_zone(raw.get("timezone")) else "the date trigger's timezone is unknown"


def flow_problem(definition: Mapping[str, Any]) -> str | None:
    """Why this flow cannot be simulated at all, or ``None``."""
    for key in ("triggers", "actions"):
        if not isinstance(definition.get(key), list | None):
            return f"its {key} are unreadable"
    if not all(isinstance(a, Mapping) for a in definition.get("actions") or []):
        return "one of its actions is unreadable"
    for trigger in definition.get("triggers") or []:
        if problem := _trigger_problem(trigger):
            return problem
    if filter_groups(definition.get("profile_filter")) is None:
        return "the flow filter is unreadable"
    reentry = definition.get("reentry_criteria")
    if reentry is not None and not (
        isinstance(reentry, Mapping)
        and isinstance(reentry.get("unit"), str)
        and _is_int(reentry.get("duration"), 0, 10**6)
    ):
        return "the re-entry criteria are unreadable"
    return None


def definition_problem(definition: Mapping[str, Any]) -> str | None:
    """Why a flow must not be written to Klaviyo: it, or any one of its steps, is unreadable."""
    if problem := flow_problem(definition):
        return problem
    for action in definition.get("actions") or []:
        if problem := action_problem(action):
            return f"action {action.get('id') or action.get('temporary_id')}: {problem}"
    return None

"""Evaluation of Klaviyo condition filters with three-valued logic.

Klaviyo filters are ``{"condition_groups": [{"conditions": [...]}, ...]}``. Per the
2026-10-15 OpenAPI spec: condition groups are combined with AND, conditions within a group
are combined with OR.

Every condition evaluates to TRUE, FALSE or UNKNOWN. UNKNOWN means "this condition type is
not modeled" (it is never used to mean "probably false"). The engine resolves UNKNOWN with an
explicit policy and reports which features were involved, so results are either exact or
honestly bounded.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum
from typing import Any

from windtunnel.checks import filter_groups
from windtunnel.state import Event, ProfileState

SECONDS = {"minute": 60, "hour": 3600, "day": 86400, "week": 7 * 86400}


class Tri(Enum):
    TRUE = "true"
    FALSE = "false"
    UNKNOWN = "unknown"

    @staticmethod
    def of(value: bool) -> Tri:
        return Tri.TRUE if value else Tri.FALSE


def any_of(values: Sequence[Tri]) -> Tri:
    if Tri.TRUE in values:
        return Tri.TRUE
    if Tri.UNKNOWN in values:
        return Tri.UNKNOWN
    return Tri.FALSE


def all_of(values: Sequence[Tri]) -> Tri:
    if Tri.FALSE in values:
        return Tri.FALSE
    if Tri.UNKNOWN in values:
        return Tri.UNKNOWN
    return Tri.TRUE


@dataclass(slots=True)
class EvalContext:
    profile: ProfileState
    now: int
    flow_id: str | None = None
    run_entered_at: int | None = None  # entry time of the run being evaluated (for flow-start)
    trigger_event: Event | None = None
    # Lists, and segments whose definition is readable. None = not checked.
    known_groups: frozenset[str] | None = None
    # Segments and flows treat a missing profile property differently (SEMANTICS.md).
    in_segment: bool = False
    # Set only while a *flow filter* is evaluated: does the flow state its re-entry criteria?
    flow_states_reentry: bool | None = None
    sample_key: str = ""  # the step (and path) a random sample is drawn for
    unknown_features: set[str] = field(default_factory=set)

    def unknown(self, feature: str) -> Tri:
        self.unknown_features.add(feature)
        return Tri.UNKNOWN


# ---------------------------------------------------------------------------------------
# Filters (applied to a single value)
# ---------------------------------------------------------------------------------------


def _parse_datetime(value: Any) -> int | None:
    if isinstance(value, (int, float)):
        return int(value)
    if not isinstance(value, str) or not value:
        return None
    text = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return int(parsed.timestamp())


def _relative_seconds(f: Mapping[str, Any], key: str = "quantity") -> int | None:
    unit = SECONDS.get(str(f.get("unit")))
    qty = f.get(key)
    if unit is None or not isinstance(qty, int):
        return None
    return unit * qty


def eval_value_filter(f: Mapping[str, Any], value: Any, ctx: EvalContext) -> Tri:
    ftype = f.get("type")
    op = f.get("operator")

    if ftype == "existence":
        is_set = value is not None and value != "" and value != []
        if op == "is-set":
            return Tri.of(is_set)
        if op == "not-set":
            return Tri.of(not is_set)
        return ctx.unknown(f"filter:existence:{op}")

    if ftype == "string":
        target = f.get("value")
        if op in ("in", "not-in") and isinstance(target, list):
            hit = value is not None and str(value) in {str(t) for t in target}
            return Tri.of(hit if op == "in" else not hit)
        if value is None:
            # A missing property never matches a positive string test; negations match.
            return Tri.of(op in ("not-equals", "not-contains", "not-starts-with", "not-ends-with"))
        s, t = str(value), "" if target is None else str(target)
        string_ops: dict[str, Callable[[], bool]] = {
            "equals": lambda: s == t,
            "not-equals": lambda: s != t,
            "contains": lambda: t in s,
            "not-contains": lambda: t not in s,
            "starts-with": lambda: s.startswith(t),
            "not-starts-with": lambda: not s.startswith(t),
            "ends-with": lambda: s.endswith(t),
            "not-ends-with": lambda: not s.endswith(t),
            "regex": lambda: re.search(t, s) is not None,
            "nregex": lambda: re.search(t, s) is None,
        }
        if isinstance(op, str) and op in string_ops:
            return Tri.of(string_ops[op]())
        return ctx.unknown(f"filter:string:{op}")

    if ftype == "numeric":
        try:
            num = float(value) if value is not None and not isinstance(value, bool) else None
        except (TypeError, ValueError):
            num = None
        if op == "between":
            start, end = f.get("start"), f.get("end")
            if num is None or start is None or end is None:
                return Tri.FALSE
            return Tri.of(float(start) <= num <= float(end))
        target = f.get("value")
        if num is None or target is None:
            return Tri.of(op == "not-equals")
        x, y = num, float(target)
        numeric_ops: dict[str, Callable[[], bool]] = {
            "equals": lambda: x == y,
            "not-equals": lambda: x != y,
            "greater-than": lambda: x > y,
            "greater-than-or-equal": lambda: x >= y,
            "less-than": lambda: x < y,
            "less-than-or-equal": lambda: x <= y,
        }
        if isinstance(op, str) and op in numeric_ops:
            return Tri.of(numeric_ops[op]())
        return ctx.unknown(f"filter:numeric:{op}")

    if ftype == "boolean":
        if op != "equals":
            return ctx.unknown(f"filter:boolean:{op}")
        return Tri.of(isinstance(value, bool) and value == f.get("value"))

    if ftype == "list":
        items = value if isinstance(value, list) else []
        if op == "contains":
            return Tri.of(f.get("value") in items)
        if op == "not-contains":
            return Tri.of(f.get("value") not in items)
        return ctx.unknown(f"filter:list:{op}")

    if ftype == "date":
        when = _parse_datetime(value)
        if op in ("before", "after"):
            bound = _parse_datetime(f.get("date"))
            if when is None or bound is None:
                return Tri.FALSE
            return Tri.of(when < bound if op == "before" else when > bound)
        if op == "between-static":
            start, end = _parse_datetime(f.get("start")), _parse_datetime(f.get("end"))
            if when is None or start is None or end is None:
                return Tri.FALSE
            return Tri.of(start <= when <= end)
        if op in ("in-the-last", "in-the-next", "at-least"):
            span = _relative_seconds(f)
            if span is None:
                return ctx.unknown(f"filter:date:{op}:unit")
            if when is None:
                return Tri.FALSE
            if op == "in-the-last":
                return Tri.of(ctx.now - span <= when <= ctx.now)
            if op == "in-the-next":
                return Tri.of(ctx.now <= when <= ctx.now + span)
            return Tri.of(when <= ctx.now - span)  # at-least N units ago
        if op == "between":
            unit = SECONDS.get(str(f.get("unit")))
            start, end = f.get("start"), f.get("end")
            if unit is None or not isinstance(start, int) or not isinstance(end, int):
                return ctx.unknown("filter:date:between")
            if when is None:
                return Tri.FALSE
            lo, hi = sorted((ctx.now - start * unit, ctx.now - end * unit))
            return Tri.of(lo <= when <= hi)
        return ctx.unknown(f"filter:date:{op}")

    return ctx.unknown(f"filter:{ftype}:{op}")


# ---------------------------------------------------------------------------------------
# Timeframes for counting events / deliveries
# ---------------------------------------------------------------------------------------


def timeframe_window(
    tf: Mapping[str, Any] | None, ctx: EvalContext
) -> tuple[int | None, int] | None:
    """Translate a timeframe filter into an inclusive (start, end) window. None = unknown."""
    if tf is None:
        return (None, ctx.now)
    op = tf.get("operator")
    if op in ("alltime", "alltime-until-now"):
        return (None, ctx.now)
    if op == "flow-start":
        if ctx.run_entered_at is None:
            return None
        # The event that started the flow happened before the entry and does not count (live,
        # VERIFY.md rule test 12). Times are whole seconds, so the entry second is left out.
        return (ctx.run_entered_at + 1, ctx.now)
    if op == "in-the-last":
        span = _relative_seconds(tf)
        return None if span is None else (ctx.now - span, ctx.now)
    if op == "at-least":
        span = _relative_seconds(tf)
        return None if span is None else (None, ctx.now - span)
    if op == "between":
        unit = SECONDS.get(str(tf.get("unit")))
        start, end = tf.get("start"), tf.get("end")
        if unit is None or not isinstance(start, int) or not isinstance(end, int):
            return None
        lo, hi = sorted((ctx.now - start * unit, ctx.now - end * unit))
        return (lo, hi)
    if op == "before":
        bound = _parse_datetime(tf.get("date"))
        return None if bound is None else (None, min(bound, ctx.now))
    if op == "after":
        bound = _parse_datetime(tf.get("date"))
        return None if bound is None else (bound, ctx.now)
    if op == "between-static":
        start, end = _parse_datetime(tf.get("start")), _parse_datetime(tf.get("end"))
        return None if start is None or end is None else (start, min(end, ctx.now))
    return None


def _event_field(event: Event, path: str) -> Any:
    if path in event.properties:
        return event.properties[path]
    current: Any = event.properties
    for part in path.split("."):
        if isinstance(current, Mapping) and part in current:
            current = current[part]
        else:
            return None
    return current


# ---------------------------------------------------------------------------------------
# Conditions
# ---------------------------------------------------------------------------------------


def _deterministic_sample(profile_id: str, salt: str, percentage: int) -> bool:
    digest = hashlib.sha256(f"{salt}:{profile_id}".encode()).digest()
    bucket = int.from_bytes(digest[:4], "big") % 100
    return bucket < percentage


def _eval_profile_metric(cond: Mapping[str, Any], ctx: EvalContext) -> Tri:
    window = timeframe_window(cond.get("timeframe_filter"), ctx)
    if window is None:
        tf = cond.get("timeframe_filter") or {}
        return ctx.unknown(f"timeframe:{tf.get('operator')}")
    start, end = window
    events = ctx.profile.events_of(str(cond.get("metric_id")), start, end)
    metric_filters = cond.get("metric_filters") or []
    kept: list[Event] = []
    for event in events:
        verdicts = [
            eval_value_filter(
                mf.get("filter") or {}, _event_field(event, str(mf.get("property"))), ctx
            )
            for mf in metric_filters
        ]
        verdict = all_of(verdicts) if verdicts else Tri.TRUE
        if verdict is Tri.UNKNOWN:
            return Tri.UNKNOWN
        if verdict is Tri.TRUE:
            kept.append(event)
    measurement = cond.get("measurement")
    if measurement == "count":
        measured: float = len(kept)
    elif measurement == "sum":
        measured = sum(float(_event_field(e, "$value") or 0) for e in kept)
    else:
        return ctx.unknown(f"profile-metric:measurement:{measurement}")
    return eval_value_filter(cond.get("measurement_filter") or {}, measured, ctx)


def _eval_consent(cond: Mapping[str, Any], ctx: EvalContext) -> Tri:
    consent = cond.get("consent") or {}
    channel = consent.get("channel")
    can_receive = consent.get("can_receive_marketing")
    status = consent.get("consent_status") or {}
    subscription = status.get("subscription")
    if status.get("filters"):
        return ctx.unknown("consent:method-filters")
    p = ctx.profile
    if channel == "email":
        current: str = p.email_consent
    elif channel == "sms":
        current = p.sms_consent
    else:
        return ctx.unknown(f"consent:channel:{channel}")
    if subscription == "any":
        receivable = p.can_receive_marketing(str(channel))
        return Tri.of(receivable if can_receive else not receivable)
    if can_receive is True and subscription in ("subscribed", "never_subscribed"):
        return Tri.of(current == subscription and p.can_receive_marketing(str(channel)))
    if can_receive is False and subscription == "unsubscribed":
        return Tri.of(current == "unsubscribed")
    return ctx.unknown(f"consent:{channel}:{can_receive}:{subscription}")


def _eval_group_membership(cond: Mapping[str, Any], ctx: EvalContext) -> Tri:
    group_ids = [str(g) for g in cond.get("group_ids") or []]
    tf = cond.get("timeframe_filter")
    window = timeframe_window(tf, ctx) if tf else (None, ctx.now)
    if window is None:
        return ctx.unknown("membership:timeframe")
    start, end = window

    def joined_at(group_id: str) -> int | None:
        if group_id in ctx.profile.lists:
            return ctx.profile.lists[group_id]
        if group_id in ctx.profile.segments:
            return ctx.profile.segments[group_id]
        return None

    def member(group_id: str) -> bool:
        joined = joined_at(group_id)
        if joined is None:
            return False
        return (start is None or joined >= start) and joined <= end

    any_member = any(member(g) for g in group_ids)
    if (
        not any_member
        and ctx.known_groups is not None
        and not ctx.known_groups.issuperset(group_ids)
    ):
        # Nobody can be seen joining it, so "not a member" would be a guess.
        return ctx.unknown("membership:list or segment not in snapshot")
    return Tri.of(any_member if cond.get("is_member") else not any_member)


def _eval_not_in_flow(cond: Mapping[str, Any], ctx: EvalContext) -> Tri:
    if ctx.flow_id is None:
        return ctx.unknown("profile-not-in-flow:no-flow-context")
    window = timeframe_window(cond.get("timeframe_filter"), ctx)
    if window is None:
        return ctx.unknown("profile-not-in-flow:timeframe")
    start, _ = window
    # The run being evaluated does not count against itself.
    cutoff = ctx.run_entered_at if ctx.run_entered_at is not None else ctx.now + 1
    entries = ctx.profile.flow_entries.get(ctx.flow_id, [])
    prior = [t for t in entries if t < cutoff and (start is None or t >= start)]
    if not prior:
        return Tri.TRUE
    if ctx.flow_states_reentry is None:
        return Tri.FALSE  # a split or message filter, not the flow filter
    if ctx.flow_states_reentry:
        return Tri.TRUE  # Klaviyo: re-entry criteria are the "single source of truth" for entry
    # Klaviyo replaced this flow filter with re-entry criteria. Live, a flow created with the
    # filter alone let the same person in again (VERIFY.md rule test 13).
    return ctx.unknown("profile-not-in-flow:flow filter without re-entry criteria")


_TRUE_WORDS = frozenset({"1", "true", "t", "yes", "y"})
_FALSE_WORDS = frozenset({"0", "false", "f", "no", "n", "none"})


def _as_boolean(value: Any) -> Any:
    """How Klaviyo reads a property in a true/false condition ("Understanding data types").

    Values outside its lists are returned unchanged and match neither "is true" nor "is false".
    """
    word = str(value).lower()
    if isinstance(value, float) and value in (0.0, 1.0):
        return bool(value)
    return True if word in _TRUE_WORDS else False if word in _FALSE_WORDS else value


def _eval_profile_property(cond: Mapping[str, Any], ctx: EvalContext) -> Tri:
    flt = cond.get("filter") or {}
    value = ctx.profile.get_property(str(cond.get("property")))
    if ctx.in_segment and value in (None, "") and flt.get("type") != "existence":
        return Tri.FALSE  # segments leave out profiles without the property, even for "is not x"
    if flt.get("type") == "boolean":
        value = _as_boolean(value)
    return eval_value_filter(flt, value, ctx)


def _eval_not_sent(cond: Mapping[str, Any], ctx: EvalContext, channel: str) -> Tri:
    window = timeframe_window(cond.get("timeframe_filter"), ctx)
    if window is None:
        return ctx.unknown(f"profile-not-sent-{channel}:timeframe")
    start, end = window
    sent = any(
        d.channel == channel and d.time <= end and (start is None or d.time >= start)
        for d in ctx.profile.deliveries
    )
    return Tri.of(not sent)


# Fields the schema requires and without which a condition would quietly mean something else.
_REQUIRED: Mapping[str, tuple[str, ...]] = {
    "profile-property": ("property", "filter"),
    "profile-group-membership": ("is_member", "group_ids"),
    "profile-metric": ("metric_id", "measurement_filter", "timeframe_filter"),
    "profile-not-in-flow": ("timeframe_filter",),
}


def eval_condition(cond: Mapping[str, Any], ctx: EvalContext) -> Tri:
    ctype = cond.get("type")
    p = ctx.profile
    if "steps" not in cond and any(k not in cond for k in _REQUIRED.get(str(ctype), ())):
        return ctx.unknown(f"condition:{ctype}:incomplete")
    if ctype == "profile-property":
        return _eval_profile_property(cond, ctx)
    if ctype == "profile-group-membership":
        return _eval_group_membership(cond, ctx)
    if ctype == "profile-marketing-consent":
        return _eval_consent(cond, ctx)
    if ctype == "profile-metric":
        if "steps" in cond:
            return ctx.unknown("profile-metric-funnel")
        return _eval_profile_metric(cond, ctx)
    if ctype == "profile-not-in-flow":
        return _eval_not_in_flow(cond, ctx)
    if ctype == "profile-not-sent-email":
        return _eval_not_sent(cond, ctx, "email")
    if ctype == "profile-not-sent-sms":
        return _eval_not_sent(cond, ctx, "sms")
    if ctype == "profile-not-sent-push":
        return _eval_not_sent(cond, ctx, "push")
    if ctype == "profile-sample":
        pct = cond.get("percentage")
        if not isinstance(pct, int):
            return ctx.unknown("profile-sample:percentage")
        # Drawn again for every run, step and path (live, VERIFY.md rule test 17), but repeatable,
        # so that two versions of an account can be compared on the same draws.
        salt = f"{ctx.flow_id}:{ctx.run_entered_at}:{ctx.sample_key}"
        return Tri.of(_deterministic_sample(p.id, salt, pct))
    if ctype == "metric-property":
        if ctx.trigger_event is None:
            return ctx.unknown("metric-property:no-trigger-event")
        metric_id = cond.get("metric_id")
        if metric_id and str(metric_id) != ctx.trigger_event.metric_id:
            return Tri.FALSE
        return eval_value_filter(
            cond.get("filter") or {}, _event_field(ctx.trigger_event, str(cond.get("field"))), ctx
        )
    return ctx.unknown(f"condition:{ctype}")


def eval_filter(flt: Mapping[str, Any] | None, ctx: EvalContext) -> Tri:
    """Evaluate a Klaviyo filter: AND over condition groups, OR within each group."""
    if not flt:
        return Tri.TRUE
    groups = filter_groups(flt)
    if groups is None:
        return ctx.unknown("filter:unreadable")
    return all_of([any_of([_eval_safely(c, ctx) for c in group]) for group in groups if group])


def _eval_safely(cond: Mapping[str, Any], ctx: EvalContext) -> Tri:
    """``eval_condition``, but a condition whose *values* make no sense is UNKNOWN.

    Examples: an invalid regular expression, or a number compared with a word. Evaluating a
    condition only reads the context, so nothing is left half-done.
    """
    try:
        return eval_condition(cond, ctx)
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, re.error):
        return ctx.unknown(f"condition:{cond.get('type')}:unreadable")

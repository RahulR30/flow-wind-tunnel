"""Plain-English rendering of Klaviyo conditions, for reports and CLI output."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from windtunnel.snapshot import AccountSnapshot


def _timeframe(tf: Mapping[str, Any] | None) -> str:
    if not tf:
        return ""
    op = tf.get("operator")
    if op == "flow-start":
        return "since starting this flow"
    if op in ("alltime", "alltime-until-now"):
        return "over all time"
    if op == "in-the-last":
        return f"in the last {tf.get('quantity')} {tf.get('unit')}s"
    if op == "at-least":
        return f"at least {tf.get('quantity')} {tf.get('unit')}s ago"
    return str(op)


def _count(mf: Mapping[str, Any]) -> str:
    op, value = mf.get("operator"), mf.get("value")
    if op == "equals" and value == 0:
        return "zero times"
    words = {
        "equals": "exactly",
        "greater-than": "more than",
        "greater-than-or-equal": "at least",
        "less-than": "fewer than",
        "less-than-or-equal": "at most",
        "not-equals": "not",
    }
    return f"{words.get(str(op), op)} {value} times"


def condition(c: Mapping[str, Any], snapshot: AccountSnapshot) -> str:
    ctype = c.get("type")
    if ctype == "profile-metric":
        name = snapshot.metric_name(str(c.get("metric_id")))
        count = _count(c.get("measurement_filter") or {})
        return f"{name} {count} {_timeframe(c.get('timeframe_filter'))}".strip()
    if ctype == "profile-not-in-flow":
        return f"has not been in this flow {_timeframe(c.get('timeframe_filter'))}".strip()
    if ctype == "profile-not-sent-email":
        return f"has not been sent an email {_timeframe(c.get('timeframe_filter'))}".strip()
    if ctype == "profile-group-membership":
        names = [
            snapshot.list_name(g)
            if g in {x.id for x in snapshot.lists}
            else snapshot.segment_name(g)
            for g in c.get("group_ids") or []
        ]
        return ("is in " if c.get("is_member") else "is not in ") + " or ".join(names)
    if ctype == "profile-marketing-consent":
        consent = c.get("consent") or {}
        verb = "can" if consent.get("can_receive_marketing") else "cannot"
        return f"{verb} receive {consent.get('channel')} marketing"
    if ctype == "profile-property":
        f = c.get("filter") or {}
        return f"{c.get('property')} {f.get('operator')} {f.get('value', '')}".strip()
    return str(ctype)


def filter_text(flt: Mapping[str, Any] | None, snapshot: AccountSnapshot) -> str:
    if not flt:
        return "(none)"
    groups = []
    for group in flt.get("condition_groups") or []:
        parts = [condition(c, snapshot) for c in group.get("conditions") or []]
        groups.append(" OR ".join(parts) if len(parts) > 1 else (parts[0] if parts else ""))
    return " AND ".join(f"({g})" if " OR " in g else g for g in groups if g)

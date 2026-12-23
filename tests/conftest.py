"""Shared builders for small, precise test accounts."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from windtunnel.snapshot import AccountSnapshot, FlowRef, ListRef, MetricRef, SegmentRef

TZ = ZoneInfo("America/New_York")
START = int(datetime(2027, 1, 4, tzinfo=TZ).timestamp())  # Monday 00:00 New York
HOUR = 3600
DAY = 86400
M = {"viewed": "MV", "cart": "MC", "checkout": "MK", "order": "MO"}


def at(day: int, hour: int, minute: int = 0) -> int:
    """Timestamp for day N (0 = start) at local hour:minute in New York."""
    base = datetime.fromtimestamp(START, TZ)
    return int(base.replace(hour=hour, minute=minute).timestamp()) + day * DAY


def email(
    aid: str,
    nxt: str | None = None,
    *,
    smart: bool = True,
    transactional: bool = False,
    status: str = "live",
    filters: dict[str, Any] | None = None,
    name: str | None = None,
) -> dict[str, Any]:
    return {
        "id": aid,
        "type": "send-email",
        "links": {"next": nxt},
        "data": {
            "status": status,
            "message": {
                "name": name or f"Email {aid}",
                "smart_sending_enabled": smart,
                "transactional": transactional,
                "additional_filters": filters,
            },
        },
    }


def delay(
    aid: str, nxt: str | None, value: int, unit: str = "hours", **extra: Any
) -> dict[str, Any]:
    return {
        "id": aid,
        "type": "time-delay",
        "links": {"next": nxt},
        "data": {"unit": unit, "value": value, "timezone": "profile", **extra},
    }


def zero_since_start(metric_id: str) -> dict[str, Any]:
    return {
        "type": "profile-metric",
        "metric_id": metric_id,
        "measurement": "count",
        "measurement_filter": {"type": "numeric", "operator": "equals", "value": 0},
        "timeframe_filter": {"type": "date", "operator": "flow-start"},
    }


def flt(*groups: list[dict[str, Any]]) -> dict[str, Any]:
    return {"condition_groups": [{"conditions": g} for g in groups]}


def metric_flow(
    fid: str,
    metric: str,
    actions: list[dict[str, Any]],
    *,
    profile_filter: dict[str, Any] | None = None,
    trigger_filter: dict[str, Any] | None = None,
    reentry: dict[str, Any] | None = None,
    status: str = "live",
) -> FlowRef:
    return FlowRef(
        id=fid,
        name=fid,
        status=status,
        definition={
            "triggers": [{"type": "metric", "id": M[metric], "trigger_filter": trigger_filter}],
            "profile_filter": profile_filter,
            "actions": actions,
            "entry_action_id": actions[0]["id"] if actions else None,
            "reentry_criteria": reentry,
        },
    )


def snapshot(*flows: FlowRef, segments: list[SegmentRef] | None = None) -> AccountSnapshot:
    return AccountSnapshot(
        account_name="test",
        timezone="America/New_York",
        metrics=[
            MetricRef(id=v, name=n)
            for n, v in zip(
                ["Viewed Product", "Added to Cart", "Started Checkout", "Placed Order"],
                M.values(),
                strict=True,
            )
        ],
        lists=[ListRef(id="L1", name="Newsletter")],
        segments=segments or [],
        flows=list(flows),
    )


@pytest.fixture
def demo_snapshot() -> AccountSnapshot:
    from windtunnel.cli import DEMO_SNAPSHOT
    from windtunnel.snapshot import load_snapshot

    return load_snapshot(DEMO_SNAPSHOT)

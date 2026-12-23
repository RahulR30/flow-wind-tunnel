"""Self-contained HTML report (no external assets; works offline, light and dark)."""

from __future__ import annotations

import html
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from jinja2 import Environment, FileSystemLoader, select_autoescape

from windtunnel import __version__
from windtunnel.analysis import Metrics, Policy
from windtunnel.describe import condition as describe_condition
from windtunnel.engine import SimulationResult
from windtunnel.fixes import AddMessageCondition, AppliedFix, SetMessageField
from windtunnel.plan import Audit, Comparison
from windtunnel.rules import Finding

TEMPLATES = Path(__file__).parent / "templates"
SEQ_RAMP = ["#cce3fd", "#9dc8f7", "#6aabf1", "#338ced", "#2370cd", "#1757ac", "#0e3d7e"]
SHORT_METRIC = {
    "Viewed Product": "Viewed",
    "Added to Cart": "Cart",
    "Started Checkout": "Checkout",
    "Placed Order": "Order",
}


@dataclass(frozen=True, slots=True)
class Chip:
    pct: float
    kind: str  # sent | skipped | event
    label: str
    time: str
    reason: str = ""


@dataclass(frozen=True, slots=True)
class Lane:
    name: str
    slot: int  # categorical slot (1-8), 0 for activity
    chips: tuple[Chip, ...]
    labels: tuple[tuple[float, str], ...] = ()  # de-collided text labels (activity lane)


@dataclass(frozen=True, slots=True)
class Timeline:
    title: str
    subtitle: str
    lanes: tuple[Lane, ...]
    ticks: tuple[tuple[float, str], ...]
    sent: int
    skipped: int
    skips: tuple[tuple[str, Chip], ...] = ()  # (lane name, chip), chronological


def _peak_window_start(result: SimulationResult, profile_id: str, hours: float) -> int | None:
    times = sorted(d.time for d in result.profiles[profile_id].deliveries)
    if not times:
        return None
    window = int(hours * 3600)
    best, best_start, lo = 0, times[0], 0
    for hi, t in enumerate(times):
        while t - times[lo] >= window:
            lo += 1
        if hi - lo + 1 > best:
            best, best_start = hi - lo + 1, times[lo]
    return best_start


def build_timeline(
    result: SimulationResult, profile_id: str, title: str, anchor: int | None = None, days: int = 3
) -> Timeline | None:
    profile = result.profiles[profile_id]
    tz = ZoneInfo(profile.timezone)
    anchor = anchor if anchor is not None else _peak_window_start(result, profile_id, 24)
    if anchor is None:
        return None
    t0 = int(
        datetime.fromtimestamp(anchor, tz)
        .replace(hour=0, minute=0, second=0, microsecond=0)
        .timestamp()
    )
    t1 = t0 + days * 86400
    span = t1 - t0

    def pct(t: int) -> float:
        return round(100.0 * (t - t0) / span, 3)

    def clock(t: int) -> str:
        return datetime.fromtimestamp(t, tz).strftime("%a %-I:%M %p")

    flow_slots = {f.id: i % 8 + 1 for i, f in enumerate(result.snapshot.flows)}
    activity: list[Chip] = []
    for e in profile.events:
        name = result.snapshot.metric_name(e.metric_id)
        if t0 <= e.time < t1 and name in SHORT_METRIC:
            activity.append(Chip(pct(e.time), "event", SHORT_METRIC[name], clock(e.time), name))
    lanes: dict[str, list[Chip]] = {}
    sent = skipped = 0
    for entry in result.trace_for(profile_id):
        if not (t0 <= entry.time < t1) or entry.flow_id is None:
            continue
        if entry.kind == "send":
            sent += 1
            label = entry.detail.split(": ", 1)[-1]
            lanes.setdefault(entry.flow_id, []).append(
                Chip(pct(entry.time), "sent", label, clock(entry.time))
            )
        elif entry.kind == "skip-send":
            label, _, reason = entry.detail.rpartition(": ")
            if reason in ("Smart Sending", "message filter", "no marketing consent"):
                skipped += 1
                lanes.setdefault(entry.flow_id, []).append(
                    Chip(pct(entry.time), "skipped", label, clock(entry.time), reason)
                )
    ordered = [
        Lane(result.flows[fid].name, flow_slots.get(fid, 1), tuple(chips))
        for fid, chips in sorted(lanes.items(), key=lambda kv: flow_slots.get(kv[0], 99))
    ]
    skips = tuple(
        sorted(
            ((lane.name, c) for lane in ordered for c in lane.chips if c.kind == "skipped"),
            key=lambda item: item[1].pct,
        )
    )
    ticks = []
    for d in range(days + 1):
        moment = datetime.fromtimestamp(t0, tz) + timedelta(days=d)
        ticks.append((round(100.0 * d / days, 3), moment.strftime("%a %b %-d")))
    return Timeline(
        title=title,
        subtitle=(
            f"{profile.email} · {profile.timezone} · "
            f"persona: {profile.properties.get('persona', 'n/a')}"
        ),
        lanes=(Lane("Shopper activity", 0, tuple(activity), _activity_labels(activity)), *ordered),
        ticks=tuple(ticks),
        sent=sent,
        skipped=skipped,
        skips=skips,
    )


def _activity_labels(
    chips: list[Chip], gap: float = 2.5, min_spacing: float = 9.0
) -> tuple[tuple[float, str], ...]:
    """One label per burst of activity ("Viewed → Cart → Checkout"), never overlapping.

    Events closer than ``gap`` percent of the axis form one burst; a burst label is dropped
    when it would sit within ``min_spacing`` percent of the previous one (the table view and
    tooltips still carry every event).
    """
    bursts: list[list[Chip]] = []
    for chip in sorted(chips, key=lambda c: c.pct):
        if bursts and chip.pct - bursts[-1][-1].pct <= gap:
            bursts[-1].append(chip)
        else:
            bursts.append([chip])
    labels: list[tuple[float, str]] = []
    for burst in bursts:
        names = list(dict.fromkeys(c.label for c in burst))
        if labels and burst[0].pct - labels[-1][0] < min_spacing:
            continue
        labels.append((burst[0].pct, " → ".join(names)))
    return tuple(labels)


def _fix_text(fix: AppliedFix, result: SimulationResult) -> dict[str, str]:
    op = fix.op
    flow = result.flows[op.flow_id]
    action = flow.actions.get(op.action_id)
    where = f"{flow.name} → {action.label if action else op.action_id}"
    if isinstance(op, AddMessageCondition):
        what = f"Add message filter: “{describe_condition(op.condition, result.snapshot)}”"
    elif isinstance(op, SetMessageField):
        names = {"smart_sending_enabled": "Smart Sending", "transactional": "Transactional"}
        what = f"Set {names[op.field]} to {'on' if op.value else 'off'}"
    else:  # pragma: no cover
        what = repr(op)
    return {
        "where": where,
        "what": what,
        "why": op.reason,
        "api": f"PATCH /api/flow-actions/{op.action_id}",
    }


def _heatmap(result: SimulationResult, metrics: Metrics) -> dict[str, Any]:
    flows = [f for f in result.snapshot.flows if metrics.by_flow.get(f.id)]
    peak = max(metrics.overlap_pairs.values(), default=0)
    rows = []
    # Upper triangle only (the matrix is symmetric): rows = all but last, cols = all but first.
    for i, a in enumerate(flows[:-1]):
        cells: list[dict[str, object] | None] = []
        for j, b in enumerate(flows[1:], start=1):
            if j <= i:
                cells.append(None)
                continue
            lo, hi = sorted((a.id, b.id))
            n = metrics.overlap_pairs.get((lo, hi), 0)
            step = (
                0
                if n == 0 or peak == 0
                else min(len(SEQ_RAMP) - 1, round((len(SEQ_RAMP) - 1) * n / peak))
            )
            cells.append(
                {
                    "n": n,
                    "color": SEQ_RAMP[step] if n else "",
                    "ink": "#ffffff" if step >= 3 else "#191919",
                }
            )
        rows.append({"name": a.name, "cells": cells})
    return {"cols": [f.name for f in flows[1:]], "rows": rows}


def _histogram(before: Metrics, after: Metrics | None) -> list[dict[str, Any]]:
    keys = sorted(set(before.pressure_histogram) | set(after.pressure_histogram if after else {}))
    peak = max(
        [
            *before.pressure_histogram.values(),
            *(after.pressure_histogram.values() if after else []),
        ],
        default=1,
    )
    return [
        {
            "k": k,
            "before": before.pressure_histogram.get(k, 0),
            "after": after.pressure_histogram.get(k, 0) if after else None,
            "hb": round(100 * before.pressure_histogram.get(k, 0) / peak, 2),
            "ha": round(100 * (after.pressure_histogram.get(k, 0) if after else 0) / peak, 2),
        }
        for k in keys
    ]


def _kpis(comparison: Comparison | None, audit: Audit) -> list[dict[str, Any]]:
    spec = [
        ("high_intent_messages_suppressed", "High-intent messages silently suppressed", "{:.0f}"),
        ("post_conversion_sends", "Reminders sent after purchase", "{:.0f}"),
        ("pct_profiles_over_pressure_threshold", "Profiles with 3+ messages in 24h", "{:.1f}%"),
        ("marketing_messages", "Marketing messages sent", "{:,.0f}"),
    ]
    out = []
    for key, label, fmt in spec:
        if comparison:
            b, a = comparison.before[key], comparison.after[key]
            delta = a.mean - b.mean
            pct = (100 * delta / b.mean) if b.mean else 0.0
            out.append(
                {
                    "label": label,
                    "value": fmt.format(a.mean),
                    "before": fmt.format(b.mean),
                    "spread": f"±{b.stdev:.1f} → ±{a.stdev:.1f}" if len(b.values) > 1 else "",
                    "delta": f"{'+' if delta > 0 else ''}{pct:.0f}%" if b.mean else "",
                    "good": delta < 0 if key != "marketing_messages" else None,
                }
            )
        else:
            out.append(
                {
                    "label": label,
                    "value": fmt.format(audit.metrics.summary()[key]),
                    "before": None,
                    "spread": "",
                    "delta": "",
                    "good": None,
                }
            )
    return out


def render_report(
    audit: Audit,
    *,
    comparison: Comparison | None = None,
    policy: Policy | None = None,
    storyteller_id: str | None = "maya",
    scenario_note: str = "",
    seeds: Sequence[int] = (),
) -> str:
    policy = policy or Policy()
    result, metrics = audit.result, audit.metrics
    after_audit = comparison.after_audits[0] if comparison else None

    timelines: list[dict[str, Any]] = []
    if storyteller_id and storyteller_id in result.profiles:
        anchor = min(
            (
                e.time
                for e in result.profiles[storyteller_id].events
                if e.time >= result.config.start
            ),
            default=None,
        )
        before_tl = build_timeline(result, storyteller_id, "Maya, before", anchor)
        after_tl = (
            build_timeline(after_audit.result, storyteller_id, "Maya, after fixes", anchor)
            if after_audit
            else None
        )
        timelines.append({"before": before_tl, "after": after_tl})
    worst = sorted(metrics.peak_in_window.items(), key=lambda kv: (-kv[1], kv[0]))[:2]
    for pid, n in worst:
        anchor = _peak_window_start(result, pid, policy.pressure_window_hours)
        timelines.append(
            {
                "before": build_timeline(
                    result, pid, f"Busiest inbox: {n} messages in 24h", anchor
                ),
                "after": build_timeline(
                    after_audit.result, pid, "Same customer, after fixes", anchor
                )
                if after_audit
                else None,
            }
        )

    applied = [_fix_text(f, result) for f in comparison.plan.applied] if comparison else []
    findings: list[Finding] = audit.findings
    unknown = sorted(
        ((f"{s} {feat}", n) for (s, feat), n in result.unknown_features.items()),
        key=lambda x: -x[1],
    )

    env = Environment(
        loader=FileSystemLoader(TEMPLATES), autoescape=select_autoescape(["html", "j2"])
    )
    template = env.get_template("report.html.j2")
    return template.render(
        version=__version__,
        account=result.snapshot.account_name,
        generated=datetime.now(ZoneInfo(result.snapshot.timezone)).strftime("%Y-%m-%d %H:%M %Z"),
        config=result.config,
        policy=policy,
        scenario_note=scenario_note,
        seeds=list(seeds),
        exact=not unknown,
        unknown=unknown[:12],
        kpis=_kpis(comparison, audit),
        findings=findings,
        flows={f.id: f.name for f in result.snapshot.flows},
        timelines=timelines,
        heatmap=_heatmap(result, metrics),
        heatmap_after=_heatmap(after_audit.result, after_audit.metrics) if after_audit else None,
        histogram=_histogram(metrics, after_audit.metrics if after_audit else None),
        applied=applied,
        rounds=len(comparison.plan.rounds) if comparison else 0,
        start=datetime.fromtimestamp(
            result.config.start, ZoneInfo(result.snapshot.timezone)
        ).strftime("%b %-d, %Y"),
        esc=html.escape,
    )

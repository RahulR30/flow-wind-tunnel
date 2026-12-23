"""Lint rules. Static rules read flow definitions; dynamic rules read simulation results.

Each finding states what is wrong, the evidence (counts and example profiles, never invented
numbers), and, where safe, a concrete fix expressed as reviewable FixOps.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

from windtunnel.analysis import Metrics, Policy, flow_intent_rank
from windtunnel.engine import SimulationResult
from windtunnel.fixes import AddMessageCondition, FixOp, SetMessageField, zero_since_flow_start
from windtunnel.model import Flow

Severity = Literal["error", "warning", "info"]


@dataclass(frozen=True, slots=True)
class Finding:
    rule: str
    severity: Severity
    title: str
    detail: str
    flow_ids: tuple[str, ...] = ()
    action_ids: tuple[str, ...] = ()
    evidence: Mapping[str, Any] = field(default_factory=dict)
    fixes: tuple[FixOp, ...] = ()


def finding_to_dict(f: Finding) -> dict[str, Any]:
    """JSON-ready view of a finding (used by ``audit --json`` and the MCP server)."""
    return {
        "rule": f.rule,
        "severity": f.severity,
        "title": f.title,
        "detail": f.detail,
        "flows": list(f.flow_ids),
        "actions": list(f.action_ids),
        "auto_fixable": bool(f.fixes),
    }


def _has_zero_since_start(flt: Mapping[str, Any] | None, metric_id: str) -> bool:
    """True if ``flt`` requires '<metric> zero times since starting this flow' on its own."""
    for group in (flt or {}).get("condition_groups") or []:
        conditions = group.get("conditions") or []
        if len(conditions) != 1:
            continue  # inside an OR group the exclusion is not guaranteed
        c = conditions[0]
        if (
            c.get("type") == "profile-metric"
            and str(c.get("metric_id")) == metric_id
            and c.get("measurement") == "count"
            and (c.get("measurement_filter") or {}).get("operator")
            in ("equals", "less-than-or-equal")
            and (c.get("measurement_filter") or {}).get("value") == 0
            and (c.get("timeframe_filter") or {}).get("operator") == "flow-start"
        ):
            return True
    return False


def _message_actions(flow: Flow) -> list[str]:
    return [a.id for a in flow.iter_actions() if a.is_message and a.status != "disabled"]


def _excludes(flow: Flow, action_id: str, metric_id: str) -> bool:
    if _has_zero_since_start(flow.profile_filter, metric_id):
        return True
    return _has_zero_since_start(
        flow.actions[action_id].message.get("additional_filters"), metric_id
    )


# ---------------------------------------------------------------------------------------
# Static rules
# ---------------------------------------------------------------------------------------


def static_findings(result: SimulationResult, policy: Policy) -> list[Finding]:
    findings: list[Finding] = []
    snapshot = result.snapshot
    conversion_id = snapshot.metric_id(policy.conversion_metric)
    for flow in result.flows.values():
        if flow.status not in result.config.include_flow_statuses:
            continue
        # WT001 graph integrity
        problems = list(flow.parse_warnings)
        cycle = flow.find_cycle()
        if cycle:
            problems.append("Cycle in action graph: " + " -> ".join(cycle))
        orphans = sorted(set(flow.actions) - flow.reachable_action_ids())
        if orphans:
            problems.append(f"Actions not connected to the entry point: {', '.join(orphans)}")
        if problems:
            findings.append(
                Finding(
                    "WT001",
                    "error",
                    f"{flow.name}: broken flow structure",
                    "; ".join(problems),
                    (flow.id,),
                    tuple(orphans),
                )
            )

        rank = flow_intent_rank(flow, result, policy)
        trig = flow.trigger
        behavioural = rank is not None or (trig is not None and trig.kind in ("list", "segment"))

        for aid in _message_actions(flow):
            action = flow.actions[aid]
            msg = action.message
            # WT002 transactional flag on marketing messages
            if behavioural and msg.get("transactional"):
                findings.append(
                    Finding(
                        "WT002",
                        "error",
                        f"{flow.name}: '{action.label}' is marked transactional",
                        "Transactional messages skip consent checks and Smart Sending. Messages in "
                        "browse/cart/checkout or list/segment flows are marketing and can reach "
                        "unsubscribed profiles when flagged transactional.",
                        (flow.id,),
                        (aid,),
                        fixes=(
                            SetMessageField(
                                flow.id,
                                aid,
                                "transactional",
                                False,
                                "Marketing message must respect consent",
                            ),
                        ),
                    )
                )
            # WT003 Smart Sending disabled (informational: sometimes deliberate)
            if not msg.get("transactional") and msg.get("smart_sending_enabled") is False:
                findings.append(
                    Finding(
                        "WT003",
                        "info",
                        f"{flow.name}: Smart Sending is off for '{action.label}'",
                        "This message ignores Smart Sending and will also start a new Smart "
                        "Sending window that can suppress other flows. Often deliberate (e.g. "
                        "welcome #1); the simulation shows its effect on other messages.",
                        (flow.id,),
                        (aid,),
                    )
                )
            if action.status in ("draft", "manual"):
                findings.append(
                    Finding(
                        "WT006",
                        "info",
                        f"{flow.name}: '{action.label}' is {action.status}",
                        "This message will not send while the flow is live.",
                        (flow.id,),
                        (aid,),
                    )
                )

        # WT004 behavioural flow without a conversion exit
        if rank is not None and conversion_id is not None:
            missing = [
                aid for aid in _message_actions(flow) if not _excludes(flow, aid, conversion_id)
            ]
            if missing:
                findings.append(
                    Finding(
                        "WT004",
                        "warning",
                        f"{flow.name}: no exit when the customer converts",
                        "Neither the flow filter nor these messages require "
                        f"'{policy.conversion_metric} "
                        "zero times since starting this flow', so customers who already bought can "
                        "still receive them.",
                        (flow.id,),
                        tuple(missing),
                        fixes=tuple(
                            AddMessageCondition(
                                flow.id,
                                aid,
                                zero_since_flow_start(conversion_id),
                                f"Skip if {policy.conversion_metric} since flow start",
                            )
                            for aid in missing
                        ),
                    )
                )

        # WT005 lower-intent flow does not yield to higher-intent activity
        if rank is not None:
            higher = [
                m for m in policy.intent_order[rank + 1 :] if snapshot.metric_id(m) is not None
            ]
            ops: list[FixOp] = []
            missing_metrics: list[str] = []
            for metric_name in higher:
                mid = str(snapshot.metric_id(metric_name))
                gaps = [aid for aid in _message_actions(flow) if not _excludes(flow, aid, mid)]
                if gaps:
                    missing_metrics.append(metric_name)
                    ops.extend(
                        AddMessageCondition(
                            flow.id, aid, zero_since_flow_start(mid), f"Yield to {metric_name}"
                        )
                        for aid in gaps
                    )
            if missing_metrics:
                findings.append(
                    Finding(
                        "WT005",
                        "warning",
                        f"{flow.name}: does not step aside for higher-intent activity",
                        "Customers who go on to " + " / ".join(missing_metrics) + " still get this "
                        "lower-intent message, which can duplicate a later flow or use up "
                        "the Smart "
                        "Sending window a more valuable message needed.",
                        (flow.id,),
                        tuple(sorted({op.action_id for op in ops})),
                        fixes=tuple(ops),
                    )
                )

    # WT007 transparency: unmodeled features
    if result.unknown_features:
        top = Counter(
            {f"{scope} {feat}": n for (scope, feat), n in result.unknown_features.items()}
        )
        findings.append(
            Finding(
                "WT007",
                "info",
                "Some features were not modeled exactly",
                f"Resolved with policy '{result.config.unknown_policy}'. "
                "Results involving them are "
                "approximate; run with the other policy to get the opposite bound.",
                evidence={"features": dict(top.most_common(10))},
            )
        )
    return findings


# ---------------------------------------------------------------------------------------
# Dynamic rules
# ---------------------------------------------------------------------------------------


def dynamic_findings(result: SimulationResult, metrics: Metrics, policy: Policy) -> list[Finding]:
    findings: list[Finding] = []
    flows = result.flows

    if metrics.over_threshold:
        top_pairs = metrics.overlap_pairs.most_common(3)
        findings.append(
            Finding(
                "WT101",
                "warning",
                f"{len(metrics.over_threshold)} profiles got {policy.pressure_threshold}+ "
                f"messages within {policy.pressure_window_hours:g}h",
                f"{metrics.pct_over_threshold:.1f}% of simulated profiles. "
                "Most frequent flow pairings: "
                + ", ".join(
                    f"{flows[a].name if a in flows else a} + "
                    f"{flows[b].name if b in flows else b} ({n})"
                    for (a, b), n in top_pairs
                ),
                evidence={"examples": metrics.over_threshold[:5]},
            )
        )

    if metrics.high_intent_suppressions:
        by_message: Counter[tuple[str, str]] = Counter(
            (s.flow_id, s.action_id) for s in metrics.high_intent_suppressions
        )
        blockers: Counter[str] = Counter(
            (
                flows[s.blocked_by.source_id].name
                if s.blocked_by and s.blocked_by.source_id in flows
                else (s.blocked_by.label if s.blocked_by else "?")
            )
            for s in metrics.high_intent_suppressions
        )
        ops: list[FixOp] = []
        for (fid, aid), _ in by_message.items():
            ops.append(
                SetMessageField(
                    fid,
                    aid,
                    "smart_sending_enabled",
                    False,
                    "High-intent message should not be suppressed by lower-intent mail",
                )
            )
        (fid0, aid0), n0 = by_message.most_common(1)[0]
        findings.append(
            Finding(
                "WT102",
                "error",
                "High-intent messages silently suppressed "
                f"{len(metrics.high_intent_suppressions)} times",
                f"Smart Sending skipped cart/checkout messages because a less important email went "
                f"first. Worst: '{flows[fid0].actions[aid0].label}' in {flows[fid0].name} ({n0}x). "
                "Blocked by: " + ", ".join(f"{k} ({v})" for k, v in blockers.most_common(3)),
                tuple(sorted({s.flow_id for s in metrics.high_intent_suppressions})),
                tuple(sorted({s.action_id for s in metrics.high_intent_suppressions})),
                evidence={"examples": [s.profile_id for s in metrics.high_intent_suppressions[:5]]},
                fixes=tuple(ops),
            )
        )

    if metrics.post_conversion:
        by_flow = Counter(p.delivery.source_id for p in metrics.post_conversion)
        findings.append(
            Finding(
                "WT103",
                "error",
                f"{len(metrics.post_conversion)} reminders sent after the customer "
                "had already bought",
                ", ".join(f"{flows[f].name}: {n}" for f, n in by_flow.most_common()),
                tuple(by_flow),
                evidence={"examples": [p.delivery.profile_id for p in metrics.post_conversion[:5]]},
            )
        )

    for fid, aid in metrics.unexercised_actions:
        findings.append(
            Finding(
                "WT104",
                "info",
                f"{flows[fid].name}: '{flows[fid].actions[aid].label}' was never reached",
                f"No simulated profile reached this step in {result.config.days} days. It may be "
                "unreachable, or the population may not exercise it.",
                (fid,),
                (aid,),
            )
        )
    for fid, aid, side in metrics.unexercised_branches:
        findings.append(
            Finding(
                "WT104",
                "info",
                f"{flows[fid].name}: split #{aid} never took the '{side}' path",
                "Possible dead branch, or a gap in the synthetic population.",
                (fid,),
                (aid,),
            )
        )
    return findings


def all_findings(result: SimulationResult, metrics: Metrics, policy: Policy) -> list[Finding]:
    order = {"error": 0, "warning": 1, "info": 2}
    found = static_findings(result, policy) + dynamic_findings(result, metrics, policy)
    return sorted(found, key=lambda f: (order[f.severity], f.rule, f.title))

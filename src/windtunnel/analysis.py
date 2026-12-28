"""Turn a simulation result into measurements: pressure, overlap, suppression, coverage."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from windtunnel.checks import filter_groups
from windtunnel.engine import SimulationResult
from windtunnel.model import Flow
from windtunnel.state import Delivery


def _is_count_since_start(c: Mapping[str, Any], metric_id: str) -> bool:
    timeframe = c.get("timeframe_filter")
    return (
        c.get("type") == "profile-metric"
        and str(c.get("metric_id")) == metric_id
        and c.get("measurement") == "count"
        and not c.get("metric_filters")  # "zero orders over $100" is not "zero orders"
        and isinstance(timeframe, Mapping)
        and timeframe.get("operator") == "flow-start"
    )


def _single_conditions(flt: Mapping[str, Any] | None) -> list[Mapping[str, Any]]:
    """Conditions that stand alone in their group (groups are ANDed, conditions ORed)."""
    return [group[0] for group in filter_groups(flt) or [] if len(group) == 1]


def _measurement(c: Mapping[str, Any]) -> tuple[Any, Any]:
    mf = c.get("measurement_filter")
    return (mf.get("operator"), mf.get("value")) if isinstance(mf, Mapping) else (None, None)


def requires_zero_since_start(flt: Mapping[str, Any] | None, metric_id: str) -> bool:
    """True if ``flt`` requires '<metric> zero times since starting this flow' on its own."""
    for c in _single_conditions(flt):
        op, value = _measurement(c)
        if (
            _is_count_since_start(c, metric_id)
            and op in ("equals", "less-than-or-equal")
            and value == 0
        ):
            return True
    return False


def requires_some_since_start(flt: Mapping[str, Any] | None, metric_id: str) -> bool:
    """True if ``flt`` requires '<metric> at least once since starting this flow' on its own."""
    for c in _single_conditions(flt):
        op, value = _measurement(c)
        if _is_count_since_start(c, metric_id) and (
            (op == "greater-than" and value == 0) or (op == "greater-than-or-equal" and value == 1)
        ):
            return True
    return False


def converted_only_actions(flow: Flow, metric_id: str) -> frozenset[str]:
    """Actions reached only through a split side that means '<metric> since flow start'.

    The NO side of 'Placed Order zero times since starting this flow' (a split with that
    one condition) is where buyers go, e.g. a thank-you email: messages there are meant for
    people who converted, so they are not reminders sent too late.
    """
    blocked: set[tuple[str, str]] = set()
    for action in flow.iter_actions():
        if action.type == "conditional-split":
            flt = action.data.get("profile_filter")
            flt = flt if isinstance(flt, Mapping) else None
            groups = filter_groups(flt) or []
            if (
                action.next_if_false
                and len(groups) == 1
                and requires_zero_since_start(flt, metric_id)
            ):
                blocked.add((action.id, action.next_if_false))
            if action.next_if_true and requires_some_since_start(flt, metric_id):
                blocked.add((action.id, action.next_if_true))
        for branch in action.branches:
            if (
                branch.next
                and not branch.is_else
                and requires_some_since_start(branch.filter, metric_id)
            ):
                blocked.add((action.id, branch.next))
    if not blocked:
        return frozenset()
    seen: set[str] = set()
    stack = [flow.entry_action_id] if flow.entry_action_id else []
    while stack:
        current = stack.pop()
        if current in seen or current not in flow.actions:
            continue
        seen.add(current)
        stack.extend(s for s in flow.actions[current].successors() if (current, s) not in blocked)
    return frozenset(flow.reachable_action_ids() - seen)


@dataclass(frozen=True, slots=True)
class Policy:
    """What "good" looks like. Every threshold is explicit and overridable."""

    pressure_window_hours: float = 24.0
    pressure_threshold: int = 3  # marketing messages per window that counts as a pile-up
    conversion_metric: str = "Placed Order"
    # Behavioural trigger metrics, lowest intent first. A flow triggered by a later metric is
    # "higher intent" than one triggered by an earlier metric.
    intent_order: tuple[str, ...] = ("Viewed Product", "Added to Cart", "Started Checkout")
    # Inbox pressure is what the customer experiences, so transactional-flagged messages
    # count too by default.
    count_transactional_in_pressure: bool = True


@dataclass(frozen=True, slots=True)
class Suppression:
    profile_id: str
    time: int
    flow_id: str
    action_id: str
    label: str
    blocked_by: Delivery | None


@dataclass(frozen=True, slots=True)
class PostConversionSend:
    delivery: Delivery
    converted_at: int


@dataclass(slots=True)
class Metrics:
    profiles: int
    profiles_messaged: int
    deliveries: int
    marketing_deliveries: int
    by_flow: Counter[str]
    by_channel: Counter[str]
    peak_in_window: dict[str, int]  # profile -> max marketing messages in any window
    pressure_histogram: Counter[int]
    over_threshold: list[str]
    overlap_pairs: Counter[tuple[str, str]]
    suppressions: list[Suppression]
    high_intent_suppressions: list[Suppression]
    post_conversion: list[PostConversionSend]
    unexercised_actions: list[tuple[str, str]]
    unexercised_branches: list[tuple[str, str, str]]
    unknown_features: Counter[tuple[str, str]] = field(default_factory=Counter)

    @property
    def pct_over_threshold(self) -> float:
        return 100.0 * len(self.over_threshold) / self.profiles if self.profiles else 0.0

    def summary(self) -> dict[str, float]:
        return {
            "profiles": self.profiles,
            "marketing_messages": self.marketing_deliveries,
            "pct_profiles_over_pressure_threshold": round(self.pct_over_threshold, 2),
            "high_intent_messages_suppressed": len(self.high_intent_suppressions),
            "post_conversion_sends": len(self.post_conversion),
            "unexercised_actions": len(self.unexercised_actions),
        }


def flow_intent_rank(flow: Flow, result: SimulationResult, policy: Policy) -> int | None:
    trig = flow.trigger
    if trig is None or trig.kind != "metric" or trig.ref_id is None:
        return None
    name = result.snapshot.metric_name(trig.ref_id)
    return policy.intent_order.index(name) if name in policy.intent_order else None


def _peak_in_window(times: list[int], window: int) -> int:
    best, lo = 0, 0
    for hi, t in enumerate(times):
        while t - times[lo] >= window:
            lo += 1
        best = max(best, hi - lo + 1)
    return best


def analyze(result: SimulationResult, policy: Policy | None = None) -> Metrics:
    policy = policy or Policy()
    window = int(policy.pressure_window_hours * 3600)
    marketing = [d for d in result.deliveries if not d.transactional]
    counted = result.deliveries if policy.count_transactional_in_pressure else marketing

    per_profile: dict[str, list[Delivery]] = defaultdict(list)
    for d in counted:
        per_profile[d.profile_id].append(d)

    peak: dict[str, int] = {}
    overlap: Counter[tuple[str, str]] = Counter()
    for pid, items in per_profile.items():
        items.sort(key=lambda d: d.time)
        peak[pid] = _peak_in_window([d.time for d in items], window)
        seen_pairs: set[tuple[str, str]] = set()
        for i, a in enumerate(items):
            for b in items[i + 1 :]:
                if b.time - a.time >= window:
                    break
                if a.source_id != b.source_id:
                    seen_pairs.add(tuple(sorted((a.source_id, b.source_id))))  # type: ignore[arg-type]
        for pair in seen_pairs:
            overlap[pair] += 1

    histogram: Counter[int] = Counter(peak.get(pid, 0) for pid in result.profiles)
    over = sorted(pid for pid, n in peak.items() if n >= policy.pressure_threshold)

    # Smart Sending suppressions, attributed to the message that caused them.
    run_by_id = {r.id: r for r in result.runs}
    conversion_id = result.snapshot.metric_id(policy.conversion_metric)
    suppressions: list[Suppression] = []
    high_intent: list[Suppression] = []
    ss_hours = result.config.smart_sending_hours
    for t in result.trace:
        if t.kind != "skip-send" or not t.detail.endswith(": Smart Sending"):
            continue
        assert t.flow_id is not None and t.action_id is not None
        flow = result.flows[t.flow_id]
        channel = flow.actions[t.action_id].channel or "email"
        horizon = t.time - int(ss_hours.get(channel, 0) * 3600)
        blocker = next(
            (
                d
                for d in reversed(result.profiles[t.profile_id].deliveries)
                if d.channel == channel and not d.transactional and horizon <= d.time <= t.time
            ),
            None,
        )
        sup = Suppression(
            t.profile_id, t.time, t.flow_id, t.action_id, flow.actions[t.action_id].label, blocker
        )
        suppressions.append(sup)
        my_rank = flow_intent_rank(flow, result, policy)
        # "High intent" = any behavioural flow above the lowest-intent trigger (e.g. cart and
        # checkout, not browse). It counts as lost when the blocker was less important.
        if my_rank is None or my_rank < 1 or blocker is None:
            continue
        # A suppression only costs something if the message should have gone out: if the
        # customer already converted, skipping it was (accidentally) correct.
        if conversion_id is not None and t.run_id is not None:
            entered = run_by_id[t.run_id].entered_at
            if result.profiles[t.profile_id].events_of(conversion_id, entered, t.time):
                continue
        blocker_rank = (
            flow_intent_rank(result.flows[blocker.source_id], result, policy)
            if blocker.source == "flow" and blocker.source_id in result.flows
            else None
        )
        if blocker_rank is None or blocker_rank < my_rank:
            high_intent.append(sup)

    # Messages from behavioural flows delivered after the profile already converted.
    post_conversion: list[PostConversionSend] = []
    for_buyers: dict[str, frozenset[str]] = {}
    if conversion_id is not None:
        send_runs = {
            (t.profile_id, t.time, t.flow_id, t.action_id): t.run_id
            for t in result.trace
            if t.kind == "send" and t.run_id is not None
        }
        for d in result.deliveries:
            if d.source != "flow":
                continue
            flow = result.flows[d.source_id]
            if flow_intent_rank(flow, result, policy) is None:
                continue
            if flow.id not in for_buyers:
                for_buyers[flow.id] = converted_only_actions(flow, conversion_id)
            if d.action_id in for_buyers[flow.id]:
                continue
            run_id = send_runs.get((d.profile_id, d.time, d.source_id, d.action_id))
            if run_id is None:
                continue
            entered = run_by_id[run_id].entered_at
            orders = result.profiles[d.profile_id].events_of(conversion_id, entered, d.time)
            if orders:
                post_conversion.append(PostConversionSend(d, orders[0].time))

    unexercised_actions: list[tuple[str, str]] = []
    unexercised_branches: list[tuple[str, str, str]] = []
    active_ids = {
        f.id for f in result.flows.values() if f.status in result.config.include_flow_statuses
    }
    for flow in result.flows.values():
        if flow.id not in active_ids:
            continue
        for aid in sorted(flow.reachable_action_ids()):
            action = flow.actions[aid]
            if result.action_hits[(flow.id, aid)] == 0:
                unexercised_actions.append((flow.id, aid))
            elif action.type in ("conditional-split", "trigger-split"):
                for side in ("yes", "no"):
                    if result.branch_hits[(flow.id, aid, side)] == 0:
                        unexercised_branches.append((flow.id, aid, side))

    return Metrics(
        profiles=len(result.profiles),
        profiles_messaged=len(per_profile),
        deliveries=len(result.deliveries),
        marketing_deliveries=len(marketing),
        by_flow=Counter(d.source_id for d in result.deliveries),
        by_channel=Counter(d.channel for d in result.deliveries),
        peak_in_window=peak,
        pressure_histogram=histogram,
        over_threshold=over,
        overlap_pairs=overlap,
        suppressions=suppressions,
        high_intent_suppressions=high_intent,
        post_conversion=post_conversion,
        unexercised_actions=unexercised_actions,
        unexercised_branches=unexercised_branches,
        unknown_features=result.unknown_features,
    )

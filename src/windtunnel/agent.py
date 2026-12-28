"""A session over one account snapshot, shaped for AI agents (used by the MCP server).

The intended loop for an agent that edits Klaviyo flows (for example through Klaviyo's own MCP
server) is: read the flow here, draft a new action definition, call :meth:`simulate_change`, and
only send the change to Klaviyo if the simulated outcome is acceptable. Nothing in this module
calls Klaviyo or writes to disk.

Comparisons use common random numbers: the same synthetic customers and the same events are
replayed against the current and the changed account, so a difference is caused by the change,
not by sampling noise. Differences are reported per seed (paired), not just as averages.
"""

from __future__ import annotations

import copy
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from windtunnel.analysis import Policy
from windtunnel.engine import Scenario, SimConfig
from windtunnel.fixes import ActionChange, find_action, replace_actions
from windtunnel.model import Flow, parse_flow
from windtunnel.plan import AUTO_FIX_RULES, Audit, audit, build_scenarios, plan_fixes
from windtunnel.rules import Finding, finding_to_dict
from windtunnel.snapshot import AccountSnapshot

# Lower is better for every metric except these, which are reported without a direction.
NEUTRAL_METRICS = frozenset({"profiles", "marketing_messages"})


class ChangeRejected(ValueError):
    """The proposed change cannot be simulated (unknown ids, cycles, unreachable steps...)."""


@dataclass(slots=True)
class WindTunnel:
    snapshot: AccountSnapshot
    start: int
    days: int = 30
    profiles: int = 500
    seeds: Sequence[int] = (1, 2, 3)
    policy: Policy = field(default_factory=Policy)
    _scenarios: list[Scenario] | None = field(default=None, init=False, repr=False)
    _baseline: list[Audit] | None = field(default=None, init=False, repr=False)

    @classmethod
    def for_snapshot(cls, snapshot: AccountSnapshot, start_date: str, **kw: Any) -> WindTunnel:
        day = datetime.fromisoformat(start_date).replace(tzinfo=ZoneInfo(snapshot.timezone))
        return cls(snapshot=snapshot, start=int(day.timestamp()), **kw)

    # -- cached baseline ---------------------------------------------------------------
    @property
    def config(self) -> SimConfig:
        return SimConfig(start=self.start, days=self.days)

    @property
    def scenarios(self) -> list[Scenario]:
        if self._scenarios is None:
            self._scenarios = build_scenarios(
                self.snapshot, self.start, self.days, self.profiles, list(self.seeds)
            )
        return self._scenarios

    @property
    def baseline(self) -> list[Audit]:
        if self._baseline is None:
            self._baseline = self._audit_all(self.snapshot)
        return self._baseline

    def _audit_all(self, snapshot: AccountSnapshot) -> list[Audit]:
        return [audit(snapshot, s, self.config, self.policy) for s in self.scenarios]

    # -- read --------------------------------------------------------------------------
    def list_flows(self) -> list[dict[str, Any]]:
        out = []
        for ref in self.snapshot.flows:
            flow = parse_flow(ref)
            out.append(
                {
                    "id": ref.id,
                    "name": ref.name,
                    "status": ref.status,
                    "trigger": _trigger_text(flow, self.snapshot),
                    "entry_action_id": flow.entry_action_id,
                    "actions": [
                        {
                            "id": a.id,
                            "type": a.type,
                            "label": a.label,
                            "status": a.status,
                            "next": list(a.successors()),
                            **(
                                {
                                    "channel": a.channel,
                                    "smart_sending_enabled": a.message.get(
                                        "smart_sending_enabled", True
                                    ),
                                    "transactional": a.message.get("transactional", False),
                                }
                                if a.is_message
                                else {}
                            ),
                        }
                        for a in flow.actions.values()
                    ],
                }
            )
        return out

    def get_action(self, flow_id: str, action_id: str) -> dict[str, Any]:
        ref = next((f for f in self.snapshot.flows if f.id == flow_id), None)
        if ref is None:
            raise ChangeRejected(f"Unknown flow {flow_id!r}")
        index = find_action(ref.definition, action_id)
        if index is None:
            raise ChangeRejected(f"Unknown action {action_id!r} in flow {flow_id!r}")
        return copy.deepcopy(dict(ref.definition["actions"][index]))

    def lint(self) -> dict[str, Any]:
        first = self.baseline[0]
        return {
            "assumptions": self._assumptions(),
            "exact": all(a.result.is_exact for a in self.baseline),
            "unknown_features": _unknown(self.baseline),
            "metrics": _stats([a.metrics.summary() for a in self.baseline]),
            "findings": [finding_to_dict(f) for f in first.findings],
        }

    def trace(self, profile_id: str = "maya", seed_index: int = 0) -> list[dict[str, Any]]:
        result = self.baseline[seed_index].result
        if profile_id not in result.profiles:
            raise ChangeRejected(f"Unknown profile {profile_id!r} (try 'maya' or 'syn-00000')")
        tz = ZoneInfo(result.profiles[profile_id].timezone)
        return [
            {
                "time": datetime.fromtimestamp(t.time, tz).isoformat(),
                "event": t.kind,
                "flow": result.flows[t.flow_id].name if t.flow_id else None,
                "action_id": t.action_id,
                "detail": t.detail,
            }
            for t in result.trace_for(profile_id)
        ]

    # -- what-if -----------------------------------------------------------------------
    def simulate_change(self, changes: Sequence[ActionChange]) -> dict[str, Any]:
        """Replay the same customers against the account with ``changes`` applied."""
        if not changes:
            raise ChangeRejected("No changes given")
        try:
            changed = replace_actions(self.snapshot, changes)
        except (KeyError, ValueError) as exc:
            raise ChangeRejected(str(exc).strip("'\"")) from exc
        warnings = self._validate(changed, changes)
        after = self._audit_all(changed)
        before = self.baseline
        return {
            "assumptions": self._assumptions(),
            "structural_warnings": warnings,
            "exact": all(a.result.is_exact for a in after),
            "unknown_features": _unknown(after),
            "metrics": _paired(
                [b.metrics.summary() for b in before], [a.metrics.summary() for a in after]
            ),
            "deliveries_by_flow": _flow_deltas(before, after),
            "findings_resolved": _finding_diff(before[0].findings, after[0].findings),
            "findings_introduced": _finding_diff(after[0].findings, before[0].findings),
            "klaviyo_requests": [
                {
                    "method": "PATCH",
                    "path": f"/api/flow-actions/{c.action_id}",
                    "body": {
                        "data": {
                            "type": "flow-action",
                            "id": c.action_id,
                            "attributes": {"definition": self.get_action_in(changed, c)},
                        }
                    },
                }
                for c in changes
            ],
        }

    def propose_fixes(self) -> dict[str, Any]:
        plan = plan_fixes(
            self.snapshot, self.scenarios[0], self.config, self.policy, AUTO_FIX_RULES
        )
        changes = [
            ActionChange(fix.op.flow_id, fix.op.action_id, fix.after)
            for round_ in plan.rounds
            for fix in round_
        ]
        # Collapse repeated edits of one action to its final definition.
        final: dict[tuple[str, str], ActionChange] = {}
        for c in changes:
            final[(c.flow_id, c.action_id)] = ActionChange(
                c.flow_id, c.action_id, self.get_action_in(plan.fixed_snapshot, c)
            )
        return {
            "fixes": [
                {
                    "round": number,
                    "rule": plan.rule_for(fix.op),
                    "flow_id": fix.op.flow_id,
                    "action_id": fix.op.action_id,
                    "kind": fix.op.kind,
                    "reason": fix.op.reason,
                }
                for number, round_ in enumerate(plan.rounds, start=1)
                for fix in round_
            ],
            "changes": [
                {"flow_id": c.flow_id, "action_id": c.action_id, "definition": dict(c.definition)}
                for c in final.values()
            ],
            "evaluation": self.simulate_change(list(final.values())) if final else None,
        }

    # -- helpers -----------------------------------------------------------------------
    @staticmethod
    def get_action_in(snapshot: AccountSnapshot, change: ActionChange) -> dict[str, Any]:
        ref = next(f for f in snapshot.flows if f.id == change.flow_id)
        index = find_action(ref.definition, change.action_id)
        assert index is not None  # replace_actions and plan_fixes already found it
        return copy.deepcopy(dict(ref.definition["actions"][index]))

    @staticmethod
    def _validate(snapshot: AccountSnapshot, changes: Sequence[ActionChange]) -> list[str]:
        warnings: list[str] = []
        flow_ids = {c.flow_id for c in changes}
        changed_actions = {(c.flow_id, c.action_id) for c in changes}
        for ref in snapshot.flows:
            if ref.id not in flow_ids:
                continue
            flow = parse_flow(ref)
            if flow.problem:
                raise ChangeRejected(f"{ref.name} cannot be simulated: {flow.problem}")
            for a in flow.iter_actions():
                if a.problem and (ref.id, a.id) in changed_actions:
                    raise ChangeRejected(f"{ref.name}: action {a.id} is unreadable: {a.problem}")
            cycle = flow.find_cycle()
            if cycle:
                raise ChangeRejected(f"{ref.name}: the change creates a cycle {' -> '.join(cycle)}")
            for link in (s for a in flow.actions.values() for s in a.successors()):
                if link not in flow.actions:
                    raise ChangeRejected(f"{ref.name}: link to unknown action {link!r}")
            orphans = set(flow.actions) - flow.reachable_action_ids()
            if orphans:
                warnings.append(f"{ref.name}: unreachable after change: {sorted(orphans)}")
            warnings.extend(f"{ref.name}: {w}" for w in flow.parse_warnings)
        return warnings

    def _assumptions(self) -> dict[str, Any]:
        return {
            "synthetic_profiles_per_seed": self.profiles + 1,
            "seeds": list(self.seeds),
            "days": self.days,
            "smart_sending_hours": dict(self.config.smart_sending_hours),
            "note": "Synthetic customers; semantics documented in docs/SEMANTICS.md.",
        }


# ---------------------------------------------------------------------------------------


def _trigger_text(flow: Flow, snapshot: AccountSnapshot) -> str:
    t = flow.trigger
    if t is None:
        return "none"
    if t.kind == "metric" and t.ref_id:
        return f"metric: {snapshot.metric_name(t.ref_id)}"
    if t.kind == "list" and t.ref_id:
        return f"added to list: {snapshot.list_name(t.ref_id)}"
    if t.kind == "segment" and t.ref_id:
        return f"added to segment: {snapshot.segment_name(t.ref_id)}"
    if t.kind == "date":
        return f"date: {t.date_property} ({t.recurrence})"
    return f"unsupported: {t.raw.get('type')}"


def _unknown(audits: Sequence[Audit]) -> list[str]:
    seen: Counter[str] = Counter()
    for a in audits:
        for (scope, feature), n in a.result.unknown_features.items():
            seen[f"{scope} {feature}"] += n
    return sorted(seen)


def _stats(summaries: Sequence[Mapping[str, float]]) -> dict[str, dict[str, Any]]:
    keys = summaries[0].keys()
    return {
        k: {"per_seed": [s[k] for s in summaries], "mean": _mean([s[k] for s in summaries])}
        for k in keys
    }


def _paired(
    before: Sequence[Mapping[str, float]], after: Sequence[Mapping[str, float]]
) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for k in before[0]:
        b = [s[k] for s in before]
        a = [s[k] for s in after]
        diffs = [round(y - x, 3) for x, y in zip(b, a, strict=True)]
        entry: dict[str, Any] = {
            "before_mean": _mean(b),
            "after_mean": _mean(a),
            "change_per_seed": diffs,
        }
        if k not in NEUTRAL_METRICS:
            entry["verdict"] = (
                "worse on every seed"
                if all(d > 0 for d in diffs)
                else "better on every seed"
                if all(d < 0 for d in diffs)
                else "unchanged"
                if all(d == 0 for d in diffs)
                else "mixed"
            )
        out[k] = entry
    return out


def _flow_deltas(before: Sequence[Audit], after: Sequence[Audit]) -> dict[str, dict[str, float]]:
    def counts(audits: Sequence[Audit]) -> Counter[str]:
        c: Counter[str] = Counter()
        for a in audits:
            for d in a.result.deliveries:
                if d.source == "flow":
                    c[a.result.flows[d.source_id].name] += 1
        return c

    b, a = counts(before), counts(after)
    n = len(before)
    return {
        name: {"before_mean": round(b[name] / n, 1), "after_mean": round(a[name] / n, 1)}
        for name in sorted(set(b) | set(a))
        if b[name] != a[name]
    }


def _finding_key(f: Finding) -> tuple[str, tuple[str, ...], tuple[str, ...]]:
    # Static rules (WT0xx) are about specific actions. Simulated rules (WT1xx) are about how
    # often something happens; their counts are in the metrics, so match them by flow only,
    # or a smaller residual would be reported as both "resolved" and "introduced".
    return (f.rule, f.flow_ids, f.action_ids if f.rule.startswith("WT0") else ())


def _finding_diff(left: Sequence[Finding], right: Sequence[Finding]) -> list[dict[str, Any]]:
    key = _finding_key

    right_keys = {key(f) for f in right}
    return [finding_to_dict(f) for f in left if key(f) not in right_keys]


def _mean(values: Sequence[float]) -> float:
    return round(sum(values) / len(values), 3) if values else 0.0

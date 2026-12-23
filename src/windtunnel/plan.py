"""High-level workflows: run an audit, plan fixes to a fixpoint, compare before/after.

Comparisons use common random numbers: the *same* synthetic scenarios are replayed against
the original and the fixed flows, so differences come from the flow changes, not from noise in
the population. Several seeds are run and reported with their spread.
"""

from __future__ import annotations

import statistics
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field

from windtunnel.analysis import Metrics, Policy, analyze
from windtunnel.engine import Scenario, SimConfig, SimulationResult, simulate
from windtunnel.fixes import AppliedFix, FixOp, apply_fixes
from windtunnel.population import PopulationConfig, generate_population, with_storyteller
from windtunnel.rules import Finding, all_findings
from windtunnel.snapshot import AccountSnapshot

AUTO_FIX_RULES: tuple[str, ...] = ("WT002", "WT004", "WT005", "WT102")


@dataclass(slots=True)
class Audit:
    snapshot: AccountSnapshot
    result: SimulationResult
    metrics: Metrics
    findings: list[Finding]


def build_scenarios(
    snapshot: AccountSnapshot,
    start: int,
    days: int,
    size: int,
    seeds: Sequence[int],
    storyteller: bool = True,
) -> list[Scenario]:
    scenarios = []
    for seed in seeds:
        sc = generate_population(snapshot, start, days, PopulationConfig(size=size, seed=seed))
        scenarios.append(with_storyteller(snapshot, sc, start) if storyteller else sc)
    return scenarios


def audit(
    snapshot: AccountSnapshot, scenario: Scenario, config: SimConfig, policy: Policy
) -> Audit:
    result = simulate(snapshot, scenario, config)
    metrics = analyze(result, policy)
    return Audit(snapshot, result, metrics, all_findings(result, metrics, policy))


@dataclass(slots=True)
class FixPlan:
    rounds: list[list[AppliedFix]]
    fixed_snapshot: AccountSnapshot
    proposed_by: list[tuple[str, FixOp]] = field(default_factory=list)  # (rule, op)

    def rule_for(self, op: FixOp) -> str | None:
        """The rule whose finding proposed ``op`` (ops hold dicts, so compare by equality)."""
        return next((rule for rule, candidate in self.proposed_by if candidate == op), None)

    @property
    def applied(self) -> list[AppliedFix]:
        return [fix for rnd in self.rounds for fix in rnd]


def plan_fixes(
    snapshot: AccountSnapshot,
    scenario: Scenario,
    config: SimConfig,
    policy: Policy,
    rules: Iterable[str] = AUTO_FIX_RULES,
    max_rounds: int = 3,
) -> FixPlan:
    """Apply auto-fixable findings, re-simulate, and repeat until nothing new is proposed.

    Iterating matters: fixing one issue can expose another (e.g. un-flagging a transactional
    message makes it subject to Smart Sending).
    """
    wanted = set(rules)
    current = snapshot
    rounds: list[list[AppliedFix]] = []
    proposed_by: list[tuple[str, FixOp]] = []
    for _ in range(max_rounds):
        found = audit(current, scenario, config, policy).findings
        proposals = [(f.rule, op) for f in found if f.rule in wanted for op in f.fixes]
        current, applied = apply_fixes(current, [op for _, op in proposals])
        if not applied:
            break
        rounds.append(applied)
        proposed_by.extend(proposals)
    return FixPlan(rounds, current, proposed_by)


@dataclass(frozen=True, slots=True)
class Stat:
    mean: float
    stdev: float
    values: tuple[float, ...] = field(default=())

    def fmt(self, digits: int = 1) -> str:
        if len(self.values) <= 1:
            return f"{self.mean:.{digits}f}"
        return f"{self.mean:.{digits}f} ± {self.stdev:.{digits}f}"


def _stat(values: list[float]) -> Stat:
    return Stat(
        statistics.fmean(values),
        statistics.stdev(values) if len(values) > 1 else 0.0,
        tuple(values),
    )


def summarize(metrics: Sequence[Metrics]) -> dict[str, Stat]:
    keys = metrics[0].summary().keys()
    return {k: _stat([float(m.summary()[k]) for m in metrics]) for k in keys}


@dataclass(slots=True)
class Comparison:
    before: dict[str, Stat]
    after: dict[str, Stat]
    plan: FixPlan
    before_audits: list[Audit]
    after_audits: list[Audit]


def compare(
    snapshot: AccountSnapshot,
    scenarios: Sequence[Scenario],
    config: SimConfig,
    policy: Policy,
    rules: Iterable[str] = AUTO_FIX_RULES,
) -> Comparison:
    """Plan fixes on the first scenario; evaluate before/after on all scenarios."""
    rules = tuple(rules)
    plan = plan_fixes(snapshot, scenarios[0], config, policy, rules)
    before = [audit(snapshot, sc, config, policy) for sc in scenarios]
    after = [audit(plan.fixed_snapshot, sc, config, policy) for sc in scenarios]
    return Comparison(
        summarize([a.metrics for a in before]),
        summarize([a.metrics for a in after]),
        plan,
        before,
        after,
    )

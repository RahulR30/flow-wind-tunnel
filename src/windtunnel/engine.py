"""Deterministic discrete-event simulator for Klaviyo flows.

The engine replays a scenario (synthetic profiles + their timestamped behaviour) through every
flow in an account snapshot on a single fast-forwarded clock, so interactions *between* flows
(shared Smart Sending windows, overlapping triggers, campaigns) are visible.

Guarantees:
* Determinism: identical inputs produce identical outputs (stable heap ordering, seeded
  sampling, no wall-clock or unordered-set iteration in decision paths).
* Explainability: every decision (entry, skip, branch, send, suppression, exit) is recorded
  in a trace with the reason.
* Honesty: unmodeled features are resolved by an explicit policy and tallied, never hidden.

The modeled semantics, with the source for each rule, are listed in docs/SEMANTICS.md.
"""

from __future__ import annotations

import calendar
import copy
import heapq
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

from windtunnel.checks import DELAY_UNIT_SECONDS, WEEKDAYS, parse_clock
from windtunnel.conditions import EvalContext, Tri, eval_filter
from windtunnel.model import Action, Flow, parse_flow
from windtunnel.snapshot import AccountSnapshot
from windtunnel.state import Delivery, EmailConsent, Event, ProfileState, SmsConsent, property_name

UnknownPolicy = Literal["pass", "fail"]


class SimulationError(RuntimeError):
    pass


# ---------------------------------------------------------------------------------------
# Scenario inputs
# ---------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class TrackEvent:
    time: int
    profile_id: str
    metric_id: str
    properties: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class AddToList:
    time: int
    profile_id: str
    list_id: str


@dataclass(frozen=True, slots=True)
class SetProperty:
    time: int
    profile_id: str
    key: str
    value: Any


@dataclass(frozen=True, slots=True)
class SetConsent:
    time: int
    profile_id: str
    channel: Literal["email", "sms"]
    status: str


@dataclass(frozen=True, slots=True)
class CampaignSend:
    time: int
    campaign_id: str
    label: str
    channel: Literal["email", "sms"]
    audience_ids: tuple[str, ...]  # list or segment ids
    excluded_ids: tuple[str, ...] = ()
    smart_sending: bool = True


Stimulus = TrackEvent | AddToList | SetProperty | SetConsent | CampaignSend


@dataclass(slots=True)
class Scenario:
    profiles: list[ProfileState]
    stimuli: list[Stimulus]
    history: list[TrackEvent] = field(default_factory=list)  # pre-start events: no triggers
    description: str = ""


# ---------------------------------------------------------------------------------------
# Configuration and results
# ---------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SimConfig:
    start: int
    days: int = 30
    # Account-level Smart Sending windows. Not exposed by the API; 16h is Klaviyo's documented
    # default for email (verify for your account). Configurable.
    smart_sending_hours: Mapping[str, float] = field(
        default_factory=lambda: {"email": 16.0, "sms": 24.0, "push": 24.0}
    )
    unknown_policy: UnknownPolicy = "pass"
    include_flow_statuses: tuple[str, ...] = ("live",)
    # Treat draft/manual message actions as live ("what happens if I turn this on?").
    treat_all_actions_as_live: bool = False
    segment_refresh_hours: float = 6.0
    max_steps_per_run: int = 1000

    @property
    def end(self) -> int:
        return self.start + self.days * 86400


TraceKind = Literal[
    "enter",
    "entry-blocked",
    "skip-action",
    "branch",
    "delay",
    "send",
    "skip-send",
    "side-effect",
    "update-profile",
    "unsupported",
    "complete",
    "campaign-send",
    "campaign-skip",
    "segment-join",
    "segment-leave",
]


@dataclass(frozen=True, slots=True)
class TraceEntry:
    time: int
    profile_id: str
    kind: TraceKind
    detail: str
    flow_id: str | None = None
    action_id: str | None = None
    run_id: int | None = None


@dataclass(slots=True)
class Run:
    id: int
    flow_id: str
    profile_id: str
    entered_at: int
    trigger_event: Event | None
    steps: int = 0
    done: bool = False
    outcome: str = "running"


@dataclass(slots=True)
class SimulationResult:
    config: SimConfig
    snapshot: AccountSnapshot
    flows: dict[str, Flow]
    profiles: dict[str, ProfileState]
    deliveries: list[Delivery]
    trace: list[TraceEntry]
    runs: list[Run]
    action_hits: Counter[tuple[str, str]]
    branch_hits: Counter[tuple[str, str, str]]
    skip_reasons: Counter[tuple[str, str, str]]  # (flow, action, reason)
    unknown_features: Counter[tuple[str, str]]  # (scope, feature)

    def trace_for(self, profile_id: str) -> list[TraceEntry]:
        return [t for t in self.trace if t.profile_id == profile_id]

    @property
    def is_exact(self) -> bool:
        return not self.unknown_features


# ---------------------------------------------------------------------------------------
# Engine
# ---------------------------------------------------------------------------------------

# Flow-control steps that the profile filter does not gate (see _step).
_UNGATED_ACTION_TYPES = frozenset(
    {"time-delay", "target-date", "conditional-split", "trigger-split", "multi-branch-split"}
)

_NO_CONSENT = "no marketing consent"  # Klaviyo: "Person Suppressed"

# A flow can add someone back to the list or segment that triggers it, without end. Nobody joins
# one this often in a day otherwise, so past this point the loop is cut and reported.
_MAX_JOINS_PER_DAY = 50

_PRIORITY_STIMULUS = 0
_PRIORITY_DATE_ENTRY = 1
_PRIORITY_STEP = 2
_PRIORITY_SEGMENT_TICK = 3


class Simulator:
    def __init__(
        self,
        snapshot: AccountSnapshot,
        config: SimConfig,
        flow_overrides: Mapping[str, Flow] | None = None,
    ) -> None:
        self.snapshot = snapshot
        self.config = config
        flows = {f.id: parse_flow(f) for f in snapshot.flows}
        if flow_overrides:
            flows.update(flow_overrides)
        self.flows = flows
        included = [f for f in flows.values() if f.status in config.include_flow_statuses]
        # Klaviyo's flows never loop, so a loop means the definition is damaged. Such a flow is
        # left out and reported: running it would send the same message over and over.
        self._left_out = {
            f.id: "flow:unreadable" if f.problem else "flow:loop"
            for f in included
            if f.problem or f.find_cycle()
        }
        self.active_flows = [f for f in included if f.id not in self._left_out]
        self.segments = {s.id: s.definition for s in snapshot.segments}
        self.received_metric = {
            "email": snapshot.metric_id("Received Email"),
            "sms": snapshot.metric_id("Received SMS"),
        }
        lists = {x.id for x in snapshot.lists}
        readable = {sid for sid, d in self.segments.items() if d}
        self._known_groups = frozenset(lists | readable)
        self._trigger_refs = {
            "metric": {m.id for m in snapshot.metrics},
            "list": lists,
            "segment": readable,
        }
        self._time_sensitive_segments = [
            sid for sid, d in self.segments.items() if d and _is_time_sensitive(d)
        ]

    # -- public -----------------------------------------------------------------------
    def run(self, scenario: Scenario) -> SimulationResult:
        # Profiles are mutated during a run; copy them so one Scenario can be replayed
        # against several flow variants (before/after comparisons with common inputs).
        self.profiles: dict[str, ProfileState] = {}
        for p in scenario.profiles:
            if p.id in self.profiles:
                raise SimulationError(f"Duplicate profile id {p.id}")
            self.profiles[p.id] = copy.deepcopy(p)
        self.deliveries: list[Delivery] = []
        self.trace: list[TraceEntry] = []
        self.runs: list[Run] = []
        self.action_hits: Counter[tuple[str, str]] = Counter()
        self.branch_hits: Counter[tuple[str, str, str]] = Counter()
        self.skip_reasons: Counter[tuple[str, str, str]] = Counter()
        self.unknown_features: Counter[tuple[str, str]] = Counter()
        self._queue: list[tuple[int, int, int, Any]] = []
        self._seq = 0
        self._event_seq = 0
        self._date_versions: dict[tuple[str, str], int] = {}

        start, end = self.config.start, self.config.end
        for flow_id, label in self._left_out.items():
            self.unknown_features[(f"flow:{flow_id}", label)] += 1
        for flow in self.active_flows:
            if flow.trigger is None or flow.trigger.kind == "unsupported":
                # The flow can never start here, which would silently understate its sends.
                kind = flow.trigger.raw.get("type") if flow.trigger else "none"
                detail = flow.trigger.raw.get("date_field_type") if flow.trigger else None
                label = f"trigger:{kind}" + (f":{detail}" if detail else "")
                self.unknown_features[(f"flow:{flow.id}", label)] += 1
            elif flow.trigger.ref_id not in self._trigger_refs.get(
                flow.trigger.kind, {flow.trigger.ref_id}
            ):
                label = f"trigger:{flow.trigger.kind} {flow.trigger.ref_id} not in snapshot"
                self.unknown_features[(f"flow:{flow.id}", label)] += 1
        for h in sorted(scenario.history, key=lambda e: (e.time, e.profile_id)):
            if h.time >= start:
                raise SimulationError("History events must precede the simulation start.")
            self._profile(h.profile_id).add_event(self._make_event(h))
        for p in self.profiles.values():  # initial segment membership never triggers flows
            self._refresh_segments(p, start, fire_triggers=False)
            self._schedule_date_triggers(p, start)
        for s in scenario.stimuli:
            if start <= s.time < end:
                self._push(s.time, _PRIORITY_STIMULUS, s)
        if self._time_sensitive_segments:
            step = max(1, int(self.config.segment_refresh_hours * 3600))
            for t in range(start + step, end, step):
                self._push(t, _PRIORITY_SEGMENT_TICK, "segment-tick")

        while self._queue:
            time, _, _, item = heapq.heappop(self._queue)
            if time >= end:
                break
            self._dispatch(time, item)

        for r in self.runs:
            if not r.done:
                r.outcome = "in-progress-at-horizon"
        return SimulationResult(
            config=self.config,
            snapshot=self.snapshot,
            flows=self.flows,
            profiles=self.profiles,
            deliveries=sorted(self.deliveries, key=lambda d: (d.time, d.profile_id)),
            trace=self.trace,
            runs=self.runs,
            action_hits=self.action_hits,
            branch_hits=self.branch_hits,
            skip_reasons=self.skip_reasons,
            unknown_features=self.unknown_features,
        )

    # -- queue ------------------------------------------------------------------------
    def _push(self, time: int, priority: int, item: Any) -> None:
        self._seq += 1
        heapq.heappush(self._queue, (time, priority, self._seq, item))

    def _dispatch(self, now: int, item: Any) -> None:
        if isinstance(item, TrackEvent):
            self._on_track(now, item)
        elif isinstance(item, AddToList):
            self._on_list_add(now, item.profile_id, item.list_id)
        elif isinstance(item, SetProperty):
            self._on_set_property(now, item)
        elif isinstance(item, SetConsent):
            self._on_set_consent(now, item)
        elif isinstance(item, CampaignSend):
            self._on_campaign(now, item)
        elif isinstance(item, tuple) and item and item[0] == "step":
            _, run_id, action_id = item
            self._step(now, self.runs[run_id], action_id)
        elif isinstance(item, tuple) and item and item[0] == "date-entry":
            _, flow_id, profile_id, version = item
            self._on_date_entry(now, flow_id, profile_id, version)
        elif item == "segment-tick":
            for p in self.profiles.values():
                self._refresh_segments(
                    p, now, fire_triggers=True, only=self._time_sensitive_segments
                )
        else:  # pragma: no cover - defensive
            raise SimulationError(f"Unknown queue item {item!r}")

    # -- helpers ----------------------------------------------------------------------
    def _profile(self, profile_id: str) -> ProfileState:
        try:
            return self.profiles[profile_id]
        except KeyError as exc:
            raise SimulationError(f"Stimulus references unknown profile {profile_id}") from exc

    def _make_event(self, s: TrackEvent) -> Event:
        self._event_seq += 1
        return Event(
            time=s.time, metric_id=s.metric_id, properties=dict(s.properties), seq=self._event_seq
        )

    def _log(self, entry: TraceEntry) -> None:
        self.trace.append(entry)

    def _resolve(self, verdict: Tri, ctx: EvalContext, scope: str) -> bool:
        for feature in sorted(ctx.unknown_features):
            self.unknown_features[(scope, feature)] += 1
        ctx.unknown_features.clear()
        if verdict is Tri.UNKNOWN:
            return self.config.unknown_policy == "pass"
        return verdict is Tri.TRUE

    def _ctx(
        self,
        profile: ProfileState,
        now: int,
        run: Run | None = None,
        flow_id: str | None = None,
        sample_key: str = "",
    ) -> EvalContext:
        return EvalContext(
            profile=profile,
            now=now,
            flow_id=run.flow_id if run else flow_id,
            run_entered_at=run.entered_at if run else None,
            trigger_event=run.trigger_event if run else None,
            known_groups=self._known_groups,
            sample_key=sample_key,
        )

    @staticmethod
    def _states_reentry(flow: Flow) -> bool:
        return flow.reentry_unit is not None and flow.reentry_duration is not None

    # -- stimuli ----------------------------------------------------------------------
    def _on_track(self, now: int, s: TrackEvent) -> None:
        profile = self._profile(s.profile_id)
        event = self._make_event(s)
        profile.add_event(event)
        self._refresh_segments(profile, now, fire_triggers=True)
        for flow in self.active_flows:
            trig = flow.trigger
            if trig and trig.kind == "metric" and trig.ref_id == s.metric_id:
                self._try_enter(now, flow, profile, trigger_event=event)

    def _on_list_add(self, now: int, profile_id: str, list_id: str) -> None:
        profile = self._profile(profile_id)
        if list_id in profile.lists:
            return  # already a member: Klaviyo does not re-trigger list flows
        profile.lists[list_id] = now
        self._refresh_segments(profile, now, fire_triggers=True)
        for flow in self.active_flows:
            trig = flow.trigger
            if trig and trig.kind == "list" and trig.ref_id == list_id:
                self._try_enter(now, flow, profile)

    def _on_set_property(self, now: int, s: SetProperty) -> None:
        profile = self._profile(s.profile_id)
        profile.properties[s.key] = s.value
        self._refresh_segments(profile, now, fire_triggers=True)
        self._schedule_date_triggers(profile, now, changed_key=s.key)

    def _on_set_consent(self, now: int, s: SetConsent) -> None:
        profile = self._profile(s.profile_id)
        if s.channel == "email":
            profile.email_consent = _as_email_consent(s.status)
        else:
            profile.sms_consent = _as_sms_consent(s.status)
        self._refresh_segments(profile, now, fire_triggers=True)

    def _on_campaign(self, now: int, c: CampaignSend) -> None:
        for profile in sorted(self.profiles.values(), key=lambda p: p.id):
            in_audience = any(g in profile.lists or g in profile.segments for g in c.audience_ids)
            excluded = any(g in profile.lists or g in profile.segments for g in c.excluded_ids)
            if not in_audience or excluded:
                continue
            reason = None
            if not profile.can_receive_marketing(c.channel):
                reason = "no marketing consent"
            elif c.smart_sending and self._smart_sending_blocks(profile, c.channel, now):
                reason = "Smart Sending"
            if reason:
                self._log(TraceEntry(now, profile.id, "campaign-skip", f"{c.label}: {reason}"))
                continue
            self._deliver(
                Delivery(now, profile.id, c.channel, "campaign", c.campaign_id, None, c.label)
            )
            self._log(TraceEntry(now, profile.id, "campaign-send", c.label))

    # -- segments ---------------------------------------------------------------------
    def _refresh_segments(
        self,
        profile: ProfileState,
        now: int,
        *,
        fire_triggers: bool,
        only: Sequence[str] | None = None,
    ) -> None:
        segment_ids = only if only is not None else list(self.segments)
        for seg_id in segment_ids:
            definition = self.segments.get(seg_id)
            if definition is None:
                continue
            ctx = self._ctx(profile, now)
            ctx.in_segment = True
            member = self._resolve(eval_filter(definition, ctx), ctx, f"segment:{seg_id}")
            was_member = seg_id in profile.segments
            if member and not was_member:
                profile.segments[seg_id] = now
                if fire_triggers:
                    self._log(
                        TraceEntry(
                            now, profile.id, "segment-join", self.snapshot.segment_name(seg_id)
                        )
                    )
                    for flow in self.active_flows:
                        trig = flow.trigger
                        if trig and trig.kind == "segment" and trig.ref_id == seg_id:
                            self._try_enter(now, flow, profile)
            elif not member and was_member:
                del profile.segments[seg_id]
                if fire_triggers:
                    self._log(
                        TraceEntry(
                            now, profile.id, "segment-leave", self.snapshot.segment_name(seg_id)
                        )
                    )

    # -- date triggers ----------------------------------------------------------------
    def _schedule_date_triggers(
        self, profile: ProfileState, now: int, changed_key: str | None = None
    ) -> None:
        for flow in self.active_flows:
            trig = flow.trigger
            if not trig or trig.kind != "date" or not trig.date_property:
                continue
            key = trig.date_property
            if changed_key is not None and property_name(changed_key) != property_name(key):
                continue
            version = self._date_versions.get((flow.id, profile.id), 0) + 1
            self._date_versions[(flow.id, profile.id)] = version
            raw_value = profile.get_property(key)
            tz_name = profile.timezone if trig.timezone in (None, "profile") else trig.timezone
            if not _all_weekdays(trig.trigger_days):
                self.unknown_features[(f"flow:{flow.id}", "date-trigger:trigger_days")] += 1
            for fire_at in _date_trigger_times(
                raw_value,
                trig.offset_value,
                trig.offset_unit,
                trig.recurrence,
                tz_name,
                now,
                self.config.end,
                trigger_time=trig.trigger_time,
            ):
                self._push(
                    fire_at, _PRIORITY_DATE_ENTRY, ("date-entry", flow.id, profile.id, version)
                )

    def _on_date_entry(self, now: int, flow_id: str, profile_id: str, version: int) -> None:
        if self._date_versions.get((flow_id, profile_id)) != version:
            return  # the date property changed after this entry was scheduled
        self._try_enter(now, self.flows[flow_id], self._profile(profile_id))

    # -- flow entry -------------------------------------------------------------------
    def _reentry_allows(self, flow: Flow, profile: ProfileState, now: int) -> bool:
        entries = profile.flow_entries.get(flow.id, [])
        if not entries:
            return True
        unit, duration = flow.reentry_unit, flow.reentry_duration
        if unit is None or duration is None:
            # Klaviyo's defaults: list and segment flows "No re-entry", metric and date flows
            # "Allow re-entry" (help center, "How to create a segment- or list-triggered flow").
            return flow.trigger is None or flow.trigger.kind not in ("list", "segment")
        if unit == "alltime":
            return duration == 0
        span = {"hour": 3600, "day": 86400, "week": 7 * 86400}.get(unit)
        if span is None:
            self.unknown_features[(f"flow:{flow.id}", f"reentry:{unit}")] += 1
            return True
        return now - entries[-1] >= duration * span

    def _try_enter(
        self, now: int, flow: Flow, profile: ProfileState, trigger_event: Event | None = None
    ) -> None:
        scope = f"flow:{flow.id}"
        if not self._reentry_allows(flow, profile, now):
            self._log(TraceEntry(now, profile.id, "entry-blocked", "re-entry criteria", flow.id))
            return
        trig = flow.trigger
        entries = profile.flow_entries.get(flow.id, [])
        if (
            trig
            and trig.kind in ("list", "segment")
            and len(entries) >= _MAX_JOINS_PER_DAY
            and entries[-_MAX_JOINS_PER_DAY] > now - 86400
        ):
            self.unknown_features[(scope, "flow:keeps re-triggering itself")] += 1
            self._log(
                TraceEntry(now, profile.id, "entry-blocked", "keeps re-triggering itself", flow.id)
            )
            return
        if trig and trig.trigger_filter:
            ctx = self._ctx(profile, now, flow_id=flow.id)
            ctx.trigger_event = trigger_event
            if not self._resolve(eval_filter(trig.trigger_filter, ctx), ctx, scope):
                self._log(TraceEntry(now, profile.id, "entry-blocked", "trigger filter", flow.id))
                return
        if flow.profile_filter:
            ctx = self._ctx(profile, now, flow_id=flow.id)
            ctx.trigger_event = trigger_event
            ctx.run_entered_at = now
            ctx.flow_states_reentry = self._states_reentry(flow)
            if not self._resolve(eval_filter(flow.profile_filter, ctx), ctx, scope):
                self._log(TraceEntry(now, profile.id, "entry-blocked", "flow filter", flow.id))
                return
        run = Run(len(self.runs), flow.id, profile.id, now, trigger_event)
        self.runs.append(run)
        profile.flow_entries.setdefault(flow.id, []).append(now)
        profile.active_runs[flow.id] = profile.active_runs.get(flow.id, 0) + 1
        self._log(TraceEntry(now, profile.id, "enter", flow.name, flow.id, run_id=run.id))
        if flow.entry_action_id is None:
            self._finish(now, run, "completed")
            return
        self._push(now, _PRIORITY_STEP, ("step", run.id, flow.entry_action_id))

    def _finish(self, now: int, run: Run, outcome: str) -> None:
        run.done = True
        run.outcome = outcome
        profile = self.profiles[run.profile_id]
        profile.active_runs[run.flow_id] = max(0, profile.active_runs.get(run.flow_id, 1) - 1)
        if outcome == "completed":
            self._log(TraceEntry(now, run.profile_id, "complete", "", run.flow_id, run_id=run.id))

    # -- action execution -------------------------------------------------------------
    def _step(self, now: int, run: Run, action_id: str | None) -> None:
        if run.done:
            return
        flow = self.flows[run.flow_id]
        profile = self.profiles[run.profile_id]
        if action_id is None or action_id not in flow.actions:
            self._finish(now, run, "completed")
            return
        run.steps += 1
        if run.steps > self.config.max_steps_per_run:
            raise SimulationError(f"Run {run.id} in flow {flow.id} exceeded max steps (cycle?)")
        action = flow.actions[action_id]
        if action.problem:
            # What this step does, or when it ends, cannot be known, so nor can what follows it.
            self.action_hits[(flow.id, action.id)] += 1
            self.unknown_features[(f"flow:{flow.id}", f"action:{action.type}:unreadable")] += 1
            self._log(
                TraceEntry(
                    now,
                    profile.id,
                    "unsupported",
                    f"{action.type} is unreadable ({action.problem}); stopping here",
                    flow.id,
                    action.id,
                    run.id,
                )
            )
            self._finish(now, run, "stopped-unreadable-step")
            return
        # Help center ("Understanding flow triggers and filters"): profile filters are checked
        # before flow actions; failing one skips that action and the person moves on to the
        # next step, where the filter is checked again. Delays and splits are not "actions"
        # in that sense and are not gated (assumption, SEMANTICS.md).
        if flow.profile_filter and action.type not in _UNGATED_ACTION_TYPES:
            ctx = self._ctx(profile, now, run, sample_key=f"flow filter:{action.id}")
            ctx.flow_states_reentry = self._states_reentry(flow)
            if not self._resolve(eval_filter(flow.profile_filter, ctx), ctx, f"flow:{flow.id}"):
                self.action_hits[(flow.id, action.id)] += 1
                reason = "flow filter"
                # A live message to someone who fails both this filter and the consent check is
                # reported by Klaviyo as "Person Suppressed", not "Fails Flow Filters" (one
                # suppressed profile, live 2026-12-24, VERIFY.md). It is skipped either way.
                if (
                    action.is_message
                    and self._is_live(action)
                    and self._lacks_consent(profile, action)
                ):
                    reason = _NO_CONSENT
                if action.is_message:
                    self.skip_reasons[(flow.id, action.id, reason)] += 1
                self._log(
                    TraceEntry(
                        now,
                        profile.id,
                        "skip-send" if action.is_message else "skip-action",
                        f"{action.label}: {reason}",
                        flow.id,
                        action.id,
                        run.id,
                    )
                )
                self._continue(now, run, action.next)
                return
        self.action_hits[(flow.id, action.id)] += 1
        handler = {
            "time-delay": self._do_delay,
            "target-date": self._do_target_date,
            "conditional-split": self._do_conditional_split,
            "trigger-split": self._do_trigger_split,
            "multi-branch-split": self._do_multi_branch,
            "update-profile": self._do_update_profile,
            "list-update": self._do_list_update,
            "send-webhook": self._do_side_effect,
            "send-internal-alert": self._do_side_effect,
        }.get(action.type)
        if action.is_message:
            self._do_send(now, run, flow, profile, action)
        elif handler is not None:
            handler(now, run, flow, profile, action)
        else:
            self._do_unsupported(now, run, flow, profile, action)

    def _continue(self, now: int, run: Run, next_id: str | None) -> None:
        if next_id is None:
            self._finish(now, run, "completed")
        else:
            self._push(now, _PRIORITY_STEP, ("step", run.id, next_id))

    def _do_delay(
        self, now: int, run: Run, flow: Flow, profile: ProfileState, action: Action
    ) -> None:
        data = action.data
        if data.get("secondary_value"):  # Klaviyo returns 0 or null when unused (live pull)
            self.unknown_features[(f"flow:{flow.id}", "time-delay:secondary_value")] += 1
        tz_name = str(data.get("timezone") or "profile")
        tz = ZoneInfo(profile.timezone if tz_name == "profile" else tz_name)
        resume = compute_delay(
            now,
            int(data.get("value") or 0),
            str(data.get("unit") or "days"),
            tz,
            until_time=data.get("delay_until_time"),
            weekdays=data.get("delay_until_weekdays"),
        )
        self._log(
            TraceEntry(
                now,
                profile.id,
                "delay",
                f"wait until {_fmt(resume, tz)}",
                flow.id,
                action.id,
                run.id,
            )
        )
        self._push(resume, _PRIORITY_STEP, ("step", run.id, action.next))

    def _do_target_date(
        self, now: int, run: Run, flow: Flow, profile: ProfileState, action: Action
    ) -> None:
        """The "target date delay" of a date-triggered flow: wait until the date itself.

        Help center ("How to create a date property-triggered flow"): the anchor "delays until
        a certain date", the day of the profile's date property, at its time of day. Klaviyo's
        API requires exactly one in every date-triggered flow, even one that starts on the
        date (live, 2026-12-24). The date is the one this run was triggered for: the entry
        day plus the trigger's "before" offset.
        """
        trig = flow.trigger
        if trig is None or trig.kind != "date":
            self._do_unsupported(now, run, flow, profile, action)
            return
        data = action.data
        if not _all_weekdays(data.get("target_days")):
            self.unknown_features[(f"flow:{flow.id}", "target-date:target_days")] += 1
        tz_name = str(data.get("timezone") or "profile")
        tz = ZoneInfo(profile.timezone if tz_name == "profile" else tz_name)
        trig_tz_name = profile.timezone if trig.timezone in (None, "profile") else trig.timezone
        entry_day = datetime.fromtimestamp(run.entered_at, ZoneInfo(trig_tz_name)).date()
        raw_date = profile.get_property(trig.date_property) if trig.date_property else None
        try:
            dom: int | None = datetime.fromisoformat(str(raw_date)[:10]).day
        except ValueError:
            dom = None
        target_day = _add_offset(entry_day, trig.offset_value, trig.offset_unit, dom)
        hh, mm, ss = parse_clock(data.get("target_time")) if data.get("target_time") else (0, 0, 0)
        target = datetime(target_day.year, target_day.month, target_day.day, hh, mm, ss, tzinfo=tz)
        resume = max(now, int(target.timestamp()))
        self._log(
            TraceEntry(
                now,
                profile.id,
                "delay",
                f"wait until target date {_fmt(resume, tz)}",
                flow.id,
                action.id,
                run.id,
            )
        )
        self._push(resume, _PRIORITY_STEP, ("step", run.id, action.next))

    def _do_conditional_split(
        self, now: int, run: Run, flow: Flow, profile: ProfileState, action: Action
    ) -> None:
        ctx = self._ctx(profile, now, run, sample_key=action.id)
        result = self._resolve(
            eval_filter(action.data.get("profile_filter"), ctx), ctx, f"flow:{flow.id}"
        )
        branch = "yes" if result else "no"
        self.branch_hits[(flow.id, action.id, branch)] += 1
        self._log(
            TraceEntry(
                now,
                profile.id,
                "branch",
                f"conditional split -> {branch}",
                flow.id,
                action.id,
                run.id,
            )
        )
        self._continue(now, run, action.next_if_true if result else action.next_if_false)

    def _do_trigger_split(
        self, now: int, run: Run, flow: Flow, profile: ProfileState, action: Action
    ) -> None:
        ctx = self._ctx(profile, now, run)
        result = self._resolve(
            eval_filter(action.data.get("trigger_filter"), ctx), ctx, f"flow:{flow.id}"
        )
        branch = "yes" if result else "no"
        self.branch_hits[(flow.id, action.id, branch)] += 1
        self._log(
            TraceEntry(
                now, profile.id, "branch", f"trigger split -> {branch}", flow.id, action.id, run.id
            )
        )
        self._continue(now, run, action.next_if_true if result else action.next_if_false)

    def _do_multi_branch(
        self, now: int, run: Run, flow: Flow, profile: ProfileState, action: Action
    ) -> None:
        chosen = None
        for branch in action.branches:
            if branch.is_else:
                chosen = branch
                break
            ctx = self._ctx(profile, now, run, sample_key=f"{action.id}:{branch.branch_id}")
            if self._resolve(eval_filter(branch.filter, ctx), ctx, f"flow:{flow.id}"):
                chosen = branch
                break
        name = chosen.branch_id if chosen else "none"
        self.branch_hits[(flow.id, action.id, name)] += 1
        self._log(
            TraceEntry(
                now, profile.id, "branch", f"multi-branch -> {name}", flow.id, action.id, run.id
            )
        )
        self._continue(now, run, chosen.next if chosen else None)

    def _is_live(self, action: Action) -> bool:
        return self.config.treat_all_actions_as_live or action.status == "live"

    def _lacks_consent(self, profile: ProfileState, action: Action) -> bool:
        # Only transactional *email* may go to non-subscribers; transactional SMS still needs
        # consent (help center, "Understanding transactional messages").
        channel = action.channel or "unknown"
        if channel == "email" and action.message.get("transactional", False):
            return False
        return not profile.can_receive_marketing(channel)

    def _do_send(
        self, now: int, run: Run, flow: Flow, profile: ProfileState, action: Action
    ) -> None:
        channel = action.channel or "unknown"
        msg = action.message
        transactional = bool(msg.get("transactional", False))
        reason: str | None = None
        if not self._is_live(action):
            reason = f"message status is {action.status}"
        elif self._lacks_consent(profile, action):
            reason = _NO_CONSENT
        else:
            filters = msg.get("additional_filters")
            if filters:
                ctx = self._ctx(profile, now, run, sample_key=action.id)
                if not self._resolve(eval_filter(filters, ctx), ctx, f"flow:{flow.id}"):
                    reason = "message filter"
            if (
                reason is None
                and not transactional
                and msg.get("smart_sending_enabled", True)
                and self._smart_sending_blocks(profile, channel, now)
            ):
                reason = "Smart Sending"
        if reason is not None:
            self.skip_reasons[(flow.id, action.id, reason)] += 1
            self._log(
                TraceEntry(
                    now,
                    profile.id,
                    "skip-send",
                    f"{action.label}: {reason}",
                    flow.id,
                    action.id,
                    run.id,
                )
            )
        else:
            self._deliver(
                Delivery(
                    now,
                    profile.id,
                    channel,
                    "flow",
                    flow.id,
                    action.id,
                    action.label,
                    transactional,
                )
            )
            self._log(
                TraceEntry(
                    now,
                    profile.id,
                    "send",
                    f"{channel}: {action.label}",
                    flow.id,
                    action.id,
                    run.id,
                )
            )
        self._continue(now, run, action.next)

    def _smart_sending_blocks(self, profile: ProfileState, channel: str, now: int) -> bool:
        """True if a non-transactional message on ``channel`` is still inside its window.

        Each delivery starts a countdown whose length is the window for its channel and
        source ("sms:flow" / "sms:campaign" override "sms": Klaviyo has separate SMS windows
        for campaigns and flows). Transactional messages never start one.
        """
        windows = self.config.smart_sending_hours
        for d in reversed(profile.deliveries):
            if d.channel != channel or d.transactional or d.time > now:
                continue
            hours = windows.get(f"{channel}:{d.source}", windows.get(channel))
            if hours and now - d.time <= int(hours * 3600):
                return True
        return False

    def _deliver(self, delivery: Delivery) -> None:
        profile = self.profiles[delivery.profile_id]
        profile.deliveries.append(delivery)
        self.deliveries.append(delivery)
        metric_id = self.received_metric.get(delivery.channel)
        if metric_id:
            self._event_seq += 1
            profile.add_event(
                Event(delivery.time, metric_id, {"$message": delivery.label}, self._event_seq)
            )

    def _do_update_profile(
        self, now: int, run: Run, flow: Flow, profile: ProfileState, action: Action
    ) -> None:
        if self._is_live(action):
            for op in action.data.get("profile_operations") or []:
                key = op.get("property_key")
                if not key:
                    continue
                value = None if op.get("operator") == "delete" else op.get("property_value")
                profile.set_property(str(key), value)
                self._schedule_date_triggers(profile, now, changed_key=str(key))
                self._log(
                    TraceEntry(
                        now,
                        profile.id,
                        "update-profile",
                        f"{property_name(str(key))}={value!r}",
                        flow.id,
                        action.id,
                        run.id,
                    )
                )
            self._refresh_segments(profile, now, fire_triggers=True)
        self._continue(now, run, action.next)

    def _do_list_update(
        self, now: int, run: Run, flow: Flow, profile: ProfileState, action: Action
    ) -> None:
        # ListUpdateActionData: {list_id, on_execution: bool}. The spec says the flag chooses
        # add/remove without saying which is which; true = add was confirmed live (VERIFY.md).
        list_id = action.data.get("list_id")
        add = action.data.get("on_execution")
        if self._is_live(action) and list_id and isinstance(add, bool):
            verb = "list-add" if add else "list-remove"
            self._log(
                TraceEntry(
                    now,
                    profile.id,
                    "update-profile",
                    f"{verb} {self.snapshot.list_name(str(list_id))}",
                    flow.id,
                    action.id,
                    run.id,
                )
            )
            if add:
                self._on_list_add(now, profile.id, str(list_id))
            elif profile.lists.pop(str(list_id), None) is not None:
                self._refresh_segments(profile, now, fire_triggers=True)
        elif self._is_live(action):
            self.unknown_features[(f"flow:{flow.id}", "list-update:incomplete")] += 1
        self._continue(now, run, action.next)

    def _do_side_effect(
        self, now: int, run: Run, flow: Flow, profile: ProfileState, action: Action
    ) -> None:
        self._log(
            TraceEntry(now, profile.id, "side-effect", action.type, flow.id, action.id, run.id)
        )
        self._continue(now, run, action.next)

    def _do_unsupported(
        self, now: int, run: Run, flow: Flow, profile: ProfileState, action: Action
    ) -> None:
        self.unknown_features[(f"flow:{flow.id}", f"action:{action.type}")] += 1
        self._log(
            TraceEntry(
                now,
                profile.id,
                "unsupported",
                f"{action.type} not modeled; passing through",
                flow.id,
                action.id,
                run.id,
            )
        )
        if action.next_if_true or action.next_if_false or action.branches:
            self._finish(now, run, "stopped-unsupported-branch")
            return
        self._continue(now, run, action.next)


# ---------------------------------------------------------------------------------------
# Pure helpers (unit-tested directly)
# ---------------------------------------------------------------------------------------


def compute_delay(
    now: int,
    value: int,
    unit: str,
    tz: ZoneInfo,
    *,
    until_time: Any = None,
    weekdays: Iterable[str] | None = None,
) -> int:
    """Resume time for a Klaviyo time-delay action.

    Wait ``value`` units; then, if ``weekdays`` is set, advance whole days until an allowed
    weekday. With ``until_time``, a delay in days counts calendar days: it resumes on the date
    ``value`` days after entry, at that local time, even if that is less than ``value`` x 24 h
    away (Klaviyo's example: enter at 4 PM, "wait 1 day until 3 PM", sent 3 PM the next day).
    For 0 days, or a delay in hours or minutes, it resumes at the next occurrence of that time.
    """
    if unit not in DELAY_UNIT_SECONDS:
        raise SimulationError(f"Unknown delay unit {unit!r}")
    allowed = {w.lower() for w in weekdays or []}
    resume = now + (0 if unit == "days" else value * DELAY_UNIT_SECONDS[unit])
    # Calendar days in the profile's timezone: "1 day" across a DST change keeps the wall-clock
    # time (assumption, SEMANTICS.md). Dates move on the wall clock, without a timezone, and are
    # converted once at the end; otherwise passing through a skipped hour would shift the time.
    wall = datetime.fromtimestamp(resume, tz).replace(tzinfo=None)
    moved = unit == "days" and value > 0
    if moved:
        wall += timedelta(days=value)
    if until_time:
        hh, mm, ss = parse_clock(until_time)
        candidate = wall.replace(hour=hh, minute=mm, second=ss, microsecond=0)
        if candidate < wall and not moved:
            candidate += timedelta(days=1)
        wall, moved = candidate, True
    if allowed:
        for _ in range(7):
            if WEEKDAYS[wall.weekday()] in allowed:
                break
            wall, moved = wall + timedelta(days=1), True
    return max(now, int(wall.replace(tzinfo=tz).timestamp())) if moved else resume


def _all_weekdays(days: Any) -> bool:
    """True if a day-of-week list restricts nothing (empty, or all seven days).

    Klaviyo fills ``trigger_days`` and ``target_days`` with all seven days when none were
    chosen (live pull, 2026-12-24).
    """
    return not days or set(WEEKDAYS) <= {str(d).lower() for d in days}


def _add_offset(day: date, value: int, unit: str, day_of_month: int | None = None) -> date:
    """``day`` moved forward by a trigger's "before the date" offset.

    For months, the entry day may have been clamped to the 28th, so the day of the month comes
    from the date property itself when it is known (clamped to the month's length).
    """
    if unit == "weeks":
        return day + timedelta(weeks=value)
    if unit == "months":
        month = day.month - 1 + value
        year, month = day.year + month // 12, month % 12 + 1
        dom = min(day_of_month or day.day, calendar.monthrange(year, month)[1])
        return date(year, month, dom)
    return day + timedelta(days=value)


def _date_trigger_times(
    raw_value: Any,
    offset_value: int,
    offset_unit: str,
    recurrence: str,
    tz_name: str,
    now: int,
    end: int,
    *,
    trigger_time: str | None = None,
) -> list[int]:
    """Entry times for a profile-property date trigger within [now, end).

    Profiles enter on the trigger day at ``trigger_time`` (required by Klaviyo's schema) in the
    trigger's timezone ("profile" = the profile's own).  Without a time, local midnight.
    """
    if not isinstance(raw_value, str) or not raw_value:
        return []
    try:
        base = datetime.fromisoformat(raw_value[:10])
    except ValueError:
        return []
    tz = ZoneInfo(tz_name)
    hh, mm, ss = parse_clock(trigger_time) if trigger_time else (0, 0, 0)

    def shift(d: datetime) -> datetime:
        if offset_unit == "days":
            return d - timedelta(days=offset_value)
        if offset_unit == "weeks":
            return d - timedelta(weeks=offset_value)
        if offset_unit == "months":
            month = d.month - offset_value
            year = d.year + (month - 1) // 12
            month = (month - 1) % 12 + 1
            return d.replace(year=year, month=month, day=min(d.day, 28))
        return d

    occurrences: list[datetime] = [base]
    horizon_year = datetime.fromtimestamp(end, tz).year + 1
    if recurrence == "annually":
        occurrences = [
            base.replace(year=y, day=min(base.day, 28) if base.month == 2 else base.day)
            for y in range(datetime.fromtimestamp(now, tz).year - 1, horizon_year + 1)
        ]
    elif recurrence == "monthly":
        start_year = datetime.fromtimestamp(now, tz).year - 1
        occurrences = [
            base.replace(year=y, month=m, day=min(base.day, 28))
            for y in range(start_year, horizon_year + 1)
            for m in range(1, 13)
        ]
    elif recurrence == "weekly":
        first = datetime.fromtimestamp(now, tz).replace(tzinfo=None) - timedelta(days=7)
        days_ahead = (base.weekday() - first.weekday()) % 7
        d = first + timedelta(days=days_ahead)
        occurrences = []
        while d.timestamp() < end + 14 * 86400:
            occurrences.append(d)
            d += timedelta(days=7)
    times = []
    for occ in occurrences:
        fire = shift(occ).replace(hour=hh, minute=mm, second=ss, microsecond=0, tzinfo=tz)
        ts = int(fire.timestamp())
        if now <= ts < end:
            times.append(ts)
    return sorted(set(times))


def _is_time_sensitive(definition: Mapping[str, Any]) -> bool:
    """True if a segment's membership can change with the passage of time alone."""
    text = repr(definition)
    return any(op in text for op in ("in-the-last", "at-least", "in-the-next", "'between'"))


def _as_email_consent(status: str) -> EmailConsent:
    if status in ("subscribed", "never_subscribed", "unsubscribed", "suppressed"):
        return status  # type: ignore[return-value]
    raise SimulationError(f"Unknown email consent status {status!r}")


def _as_sms_consent(status: str) -> SmsConsent:
    if status in ("subscribed", "never_subscribed", "unsubscribed"):
        return status  # type: ignore[return-value]
    raise SimulationError(f"Unknown SMS consent status {status!r}")


def _fmt(ts: int, tz: ZoneInfo) -> str:
    return datetime.fromtimestamp(ts, tz).strftime("%a %b %d %H:%M %Z")


def simulate(
    snapshot: AccountSnapshot,
    scenario: Scenario,
    config: SimConfig,
    flow_overrides: Mapping[str, Flow] | None = None,
) -> SimulationResult:
    return Simulator(snapshot, config, flow_overrides).run(scenario)

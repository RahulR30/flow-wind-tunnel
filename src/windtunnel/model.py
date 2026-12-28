"""Intermediate representation (IR) of Klaviyo flow definitions.

Design rule: the raw Klaviyo JSON is the source of truth. The IR is a *view* over it that
exposes graph structure (links between actions) and the fields the simulator understands.
Anything the IR does not model is kept, flagged ``supported=False``, and surfaced to the user;
it is never silently dropped or guessed at.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

from windtunnel.checks import action_problem, flow_problem
from windtunnel.snapshot import FlowRef

# Action types whose semantics the engine models exactly (see docs/SEMANTICS.md).
SUPPORTED_ACTION_TYPES: frozenset[str] = frozenset(
    {
        "time-delay",
        "conditional-split",
        "trigger-split",
        "multi-branch-split",
        "send-email",
        "send-sms",
        "send-push-notification",
        "send-whatsapp",
        "send-webhook",
        "send-internal-alert",
        "update-profile",
        "list-update",
        "ab-test",
    }
)

MESSAGE_ACTION_TYPES: frozenset[str] = frozenset(
    {"send-email", "send-sms", "send-push-notification", "send-whatsapp"}
)

CHANNEL_BY_ACTION: Mapping[str, str] = {
    "send-email": "email",
    "send-sms": "sms",
    "send-push-notification": "push",
    "send-whatsapp": "whatsapp",
}

TriggerKind = Literal["metric", "list", "segment", "date", "unsupported"]


@dataclass(frozen=True, slots=True)
class Trigger:
    kind: TriggerKind
    raw: Mapping[str, Any]
    ref_id: str | None = None  # metric / list / segment id
    trigger_filter: Mapping[str, Any] | None = None  # metric trigger filter (event properties)
    # Date-trigger fields
    date_property: str | None = None
    offset_value: int = 0
    offset_unit: str = "days"
    recurrence: str = "never"
    trigger_time: str | None = None
    timezone: str | None = None  # "profile" or an IANA name
    trigger_days: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Action:
    id: str
    type: str
    raw: Mapping[str, Any]
    next: str | None = None
    next_if_true: str | None = None
    next_if_false: str | None = None
    # multi-branch-split: ordered (branch_id, filter, next, is_else)
    branches: tuple[Branch, ...] = ()
    problem: str | None = None  # why the step cannot be simulated (see checks.py)

    @property
    def supported(self) -> bool:
        return self.type in SUPPORTED_ACTION_TYPES

    @property
    def data(self) -> Mapping[str, Any]:
        value = self.raw.get("data")
        return value if isinstance(value, Mapping) else {}

    @property
    def is_message(self) -> bool:
        return self.type in MESSAGE_ACTION_TYPES or self.type == "ab-test"

    @property
    def message(self) -> Mapping[str, Any]:
        """The message payload of a send action (for ab-test: the main action's message)."""
        if self.type == "ab-test":
            main = self.data.get("main_action")
            if isinstance(main, Mapping):
                inner = main.get("data")
                if isinstance(inner, Mapping):
                    msg = inner.get("message")
                    return msg if isinstance(msg, Mapping) else {}
            return {}
        msg = self.data.get("message")
        return msg if isinstance(msg, Mapping) else {}

    @property
    def channel(self) -> str | None:
        if self.type == "ab-test":
            main = self.data.get("main_action")
            main_type = main.get("type") if isinstance(main, Mapping) else None
            return CHANNEL_BY_ACTION.get(str(main_type))
        return CHANNEL_BY_ACTION.get(self.type)

    @property
    def status(self) -> str:
        """Per-action status (draft/manual/live/disabled). Klaviyo's schema defaults to draft."""
        status = self.data.get("status")
        if status is None and self.type == "ab-test":
            main = self.data.get("main_action")
            if isinstance(main, Mapping) and isinstance(main.get("data"), Mapping):
                status = main["data"].get("status")
        return str(status) if status is not None else "draft"

    @property
    def label(self) -> str:
        msg = self.message
        for key in ("name", "subject_line", "body"):
            value = msg.get(key)
            if isinstance(value, str) and value:
                return value if len(value) <= 60 else value[:57] + "..."
        return f"{self.type} #{self.id}"

    def successors(self) -> tuple[str, ...]:
        out: list[str] = []
        for target in (self.next, self.next_if_true, self.next_if_false):
            if target is not None:
                out.append(target)
        out.extend(b.next for b in self.branches if b.next is not None)
        return tuple(dict.fromkeys(out))


@dataclass(frozen=True, slots=True)
class Branch:
    branch_id: str
    filter: Mapping[str, Any] | None
    next: str | None
    is_else: bool
    order: int


@dataclass(frozen=True, slots=True)
class Flow:
    id: str
    name: str
    status: str
    triggers: tuple[Trigger, ...]
    profile_filter: Mapping[str, Any] | None
    actions: Mapping[str, Action]
    entry_action_id: str | None
    reentry_unit: str | None
    reentry_duration: int | None
    raw: Mapping[str, Any]
    parse_warnings: tuple[str, ...] = field(default=())
    problem: str | None = None  # why the flow cannot be simulated at all (see checks.py)

    @property
    def trigger(self) -> Trigger | None:
        return self.triggers[0] if self.triggers else None

    def iter_actions(self) -> Iterator[Action]:
        yield from self.actions.values()

    def reachable_action_ids(self) -> set[str]:
        seen: set[str] = set()
        stack = [self.entry_action_id] if self.entry_action_id else []
        while stack:
            current = stack.pop()
            if current in seen or current not in self.actions:
                continue
            seen.add(current)
            stack.extend(self.actions[current].successors())
        return seen

    def find_cycle(self) -> list[str] | None:
        """Return one cycle in the action graph, if any (flows are expected to be DAGs).

        Depth-first with an explicit stack, so a very long flow cannot hit the recursion limit.
        """
        finished: set[str] = set()
        for root in self.actions:
            if root in finished:
                continue
            path = [root]  # the steps currently being explored, in order
            on_path = {root}
            todo = [iter(self.actions[root].successors())]
            while todo:
                succ = next(todo[-1], None)
                if succ is None:
                    todo.pop()
                    done = path.pop()
                    on_path.discard(done)
                    finished.add(done)
                elif succ in on_path:
                    return [*path[path.index(succ) :], succ]
                elif succ in self.actions and succ not in finished:
                    path.append(succ)
                    on_path.add(succ)
                    todo.append(iter(self.actions[succ].successors()))
        return None


def _str_or_none(value: Any) -> str | None:
    return None if value is None else str(value)


def _action_id(raw: Mapping[str, Any]) -> str | None:
    return _str_or_none(raw.get("id") or raw.get("temporary_id"))


def _parse_trigger(raw: Mapping[str, Any]) -> Trigger:
    kind = raw.get("type")
    if kind == "metric":
        return Trigger(
            kind="metric",
            raw=raw,
            ref_id=_str_or_none(raw.get("id")),
            trigger_filter=raw.get("trigger_filter"),
        )
    if kind in ("list", "segment"):
        return Trigger(kind=kind, raw=raw, ref_id=_str_or_none(raw.get("id")))
    if kind == "date" and raw.get("date_field_type") == "profile-property":
        return Trigger(
            kind="date",
            raw=raw,
            date_property=_str_or_none(raw.get("date_profile_property")),
            offset_value=int(raw.get("timedelta_value_before_date") or 0),
            offset_unit=str(raw.get("timedelta_unit_before_date") or "weeks"),
            recurrence=str(raw.get("recurrence_frequency") or "monthly"),
            trigger_time=_str_or_none(raw.get("trigger_time")),
            timezone=_str_or_none(raw.get("timezone")) or "profile",
            trigger_days=tuple(str(d) for d in raw.get("trigger_days") or ()),
        )
    return Trigger(kind="unsupported", raw=raw)


def _parse_action(raw: Mapping[str, Any], warnings: list[str]) -> Action | None:
    action_id = _action_id(raw)
    action_type = raw.get("type")
    if action_id is None or not isinstance(action_type, str):
        warnings.append(f"Skipped an action without id/type: {dict(raw)!r:.120}")
        return None
    problem = action_problem(raw)
    if problem:
        warnings.append(f"Action {action_id} ({action_type}) cannot be simulated: {problem}.")
    links = raw.get("links") if isinstance(raw.get("links"), Mapping) else {}
    assert isinstance(links, Mapping)
    branches: list[Branch] = []
    if action_type == "multi-branch-split" and not problem:
        data = raw.get("data") if isinstance(raw.get("data"), Mapping) else {}
        assert isinstance(data, Mapping)
        for index, b in enumerate(data.get("branches") or []):
            b_links = b.get("links") if isinstance(b.get("links"), Mapping) else {}
            branches.append(
                Branch(
                    branch_id=str(b.get("branch_id")),
                    filter=b.get("branch_filter"),
                    next=_str_or_none(b_links.get("next")),
                    is_else=bool(b.get("is_else", False)),
                    order=int(b["order"]) if b.get("order") is not None else index,
                )
            )
        branches.sort(key=lambda br: (br.is_else, br.order))
    return Action(
        id=action_id,
        type=action_type,
        raw=raw,
        next=_str_or_none(links.get("next")),
        next_if_true=_str_or_none(links.get("next_if_true")),
        next_if_false=_str_or_none(links.get("next_if_false")),
        branches=tuple(branches),
        problem=problem,
    )


def parse_flow(ref: FlowRef) -> Flow:
    definition = ref.definition
    if problem := flow_problem(definition):
        return Flow(
            id=ref.id,
            name=ref.name,
            status=ref.status,
            triggers=(),
            profile_filter=None,
            actions={},
            entry_action_id=None,
            reentry_unit=None,
            reentry_duration=None,
            raw=definition,
            parse_warnings=(f"This flow cannot be simulated: {problem}.",),
            problem=problem,
        )
    warnings: list[str] = []
    triggers = tuple(_parse_trigger(t) for t in definition.get("triggers") or [])
    if len(triggers) > 1:
        warnings.append("Flow has more than one trigger; only the first is simulated.")
    actions: dict[str, Action] = {}
    for raw_action in definition.get("actions") or []:
        parsed = _parse_action(raw_action, warnings)
        if parsed is None:
            continue
        if parsed.id in actions:
            warnings.append(f"Duplicate action id {parsed.id}; keeping the first.")
            continue
        actions[parsed.id] = parsed
    reentry = definition.get("reentry_criteria")
    reentry_unit = reentry.get("unit") if isinstance(reentry, Mapping) else None
    reentry_duration = reentry.get("duration") if isinstance(reentry, Mapping) else None
    entry = _str_or_none(definition.get("entry_action_id"))
    if entry is not None and entry not in actions:
        warnings.append(f"entry_action_id {entry} does not match any action.")
    for action in actions.values():
        for succ in action.successors():
            if succ not in actions:
                warnings.append(f"Action {action.id} links to missing action {succ}.")
    return Flow(
        id=ref.id,
        name=ref.name,
        status=ref.status,
        triggers=triggers,
        profile_filter=definition.get("profile_filter"),
        actions=actions,
        entry_action_id=entry,
        reentry_unit=str(reentry_unit) if reentry_unit is not None else None,
        reentry_duration=int(reentry_duration) if reentry_duration is not None else None,
        raw=definition,
        parse_warnings=tuple(warnings),
    )

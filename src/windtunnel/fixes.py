"""Fixes: small, reviewable edits to flow definitions.

Every fix is expressed as an operation on a single flow action's raw definition, because
``PATCH /api/flow-actions/{id}`` (API 2026-10-15) accepts a full action definition, while
``PATCH /api/flows/{id}`` can only change a flow's status. Keeping fixes action-scoped means
each one can be written back in place *or* bundled into a new draft flow, and reviewed as a
JSON diff before anything touches a live account.
"""

from __future__ import annotations

import copy
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Literal

from windtunnel.checks import definition_problem, filter_groups
from windtunnel.snapshot import AccountSnapshot, FlowRef


@dataclass(frozen=True, slots=True)
class AddMessageCondition:
    """AND a new condition group into a message's additional_filters."""

    flow_id: str
    action_id: str
    condition: Mapping[str, Any]
    reason: str
    kind: Literal["add-message-condition"] = "add-message-condition"


@dataclass(frozen=True, slots=True)
class SetMessageField:
    flow_id: str
    action_id: str
    field: Literal["smart_sending_enabled", "transactional"]
    value: bool
    reason: str
    kind: Literal["set-message-field"] = "set-message-field"


FixOp = AddMessageCondition | SetMessageField


def zero_since_flow_start(metric_id: str) -> dict[str, Any]:
    """'<metric> zero times since starting this flow' (FlowsProfileMetricCondition)."""
    return {
        "type": "profile-metric",
        "metric_id": metric_id,
        "measurement": "count",
        "measurement_filter": {"type": "numeric", "operator": "equals", "value": 0},
        "timeframe_filter": {"type": "date", "operator": "flow-start"},
    }


def _messages_of(action: dict[str, Any]) -> list[dict[str, Any]]:
    """Every message an action can send: for an A/B test, the main action and each variation."""
    data = action.setdefault("data", {})
    if action.get("type") != "ab-test":
        return [data.setdefault("message", {})]
    main = data.setdefault("main_action", {})
    holders = [main.setdefault("data", {})]
    experiment = data.get("current_experiment")
    if isinstance(experiment, dict):
        for variation in experiment.get("variations") or []:
            if isinstance(variation, dict):
                holders.append(variation.setdefault("data", {}))
    return [h.setdefault("message", {}) for h in holders]


def _without_nulls(value: Any) -> Any:
    """Drop null-valued keys: Klaviyo echoes conditions back with e.g. ``metric_filters: null``."""
    if isinstance(value, Mapping):
        return {k: _without_nulls(v) for k, v in value.items() if v is not None}
    if isinstance(value, list):
        return [_without_nulls(v) for v in value]
    return value


def _condition_present(message: Mapping[str, Any], condition: Mapping[str, Any]) -> bool:
    """True if the message already requires ``condition``.

    Only a group holding nothing else counts: conditions within a group are alternatives (OR),
    so next to another one the condition can be bypassed.
    """
    wanted = _without_nulls(condition)
    groups = filter_groups(message.get("additional_filters")) or []
    return any(len(group) == 1 and _without_nulls(group[0]) == wanted for group in groups)


def apply_op_to_action(action: dict[str, Any], op: FixOp) -> bool:
    """Mutate one raw action definition in place. Returns True if anything changed.

    An A/B test gets the change on its main action and on every variation, so the fix holds
    whichever version Klaviyo sends.
    """
    changed = False
    for message in _messages_of(action):
        if isinstance(op, AddMessageCondition):
            if _condition_present(message, op.condition):
                continue
            filters = message.get("additional_filters") or {"condition_groups": []}
            filters = copy.deepcopy(dict(filters))
            filters.setdefault("condition_groups", []).append({"conditions": [dict(op.condition)]})
            message["additional_filters"] = filters
            changed = True
        elif message.get(op.field) != op.value:
            message[op.field] = op.value
            changed = True
    return changed


def find_action(definition: Mapping[str, Any], action_id: str) -> int | None:
    """Index of an action by its id (or temporary id), skipping entries that are not actions."""
    for i, action in enumerate(definition.get("actions") or []):
        if isinstance(action, Mapping):
            own = action.get("id") or action.get("temporary_id")
            if own is not None and str(own) == action_id:
                return i
    return None


@dataclass(frozen=True, slots=True)
class AppliedFix:
    op: FixOp
    before: Mapping[str, Any]
    after: Mapping[str, Any]


def apply_fixes(
    snapshot: AccountSnapshot, ops: Iterable[FixOp]
) -> tuple[AccountSnapshot, list[AppliedFix]]:
    """Return a new snapshot with ``ops`` applied, plus a per-action before/after record."""
    flows = {f.id: copy.deepcopy(f.definition) for f in snapshot.flows}
    applied: list[AppliedFix] = []
    for op in ops:
        definition = flows.get(op.flow_id)
        if definition is None:
            raise KeyError(f"Unknown flow {op.flow_id}")
        index = find_action(definition, op.action_id)
        if index is None:
            raise KeyError(f"Unknown action {op.action_id} in flow {op.flow_id}")
        action = definition["actions"][index]
        before = copy.deepcopy(action)
        if apply_op_to_action(action, op):
            applied.append(AppliedFix(op, before, copy.deepcopy(action)))
    new_flows = [
        FlowRef(id=f.id, name=f.name, status=f.status, definition=flows[f.id])
        for f in snapshot.flows
    ]
    return snapshot.model_copy(update={"flows": new_flows}), applied


@dataclass(frozen=True, slots=True)
class ActionChange:
    """Replace one action's whole definition (the body of ``PATCH /api/flow-actions/{id}``)."""

    flow_id: str
    action_id: str
    definition: Mapping[str, Any]


def replace_actions(snapshot: AccountSnapshot, changes: Iterable[ActionChange]) -> AccountSnapshot:
    """Return a new snapshot with whole action definitions replaced.

    The replacement must keep the action's id (Klaviyo addresses actions by id); its links may
    change. Raises ``KeyError`` for unknown flows/actions and ``ValueError`` for an id mismatch.
    """
    flows = {f.id: copy.deepcopy(f.definition) for f in snapshot.flows}
    for change in changes:
        definition = flows.get(change.flow_id)
        if definition is None:
            raise KeyError(f"Unknown flow {change.flow_id}")
        index = find_action(definition, change.action_id)
        if index is None:
            raise KeyError(f"Unknown action {change.action_id} in flow {change.flow_id}")
        new_id = change.definition.get("id")
        if new_id is not None and str(new_id) != change.action_id:
            raise ValueError(f"Definition id {new_id!r} does not match action {change.action_id}")
        actions = definition["actions"]
        replacement = copy.deepcopy(dict(change.definition))
        replacement["id"] = actions[index].get("id")
        actions[index] = replacement
    new_flows = [
        FlowRef(id=f.id, name=f.name, status=f.status, definition=flows[f.id])
        for f in snapshot.flows
    ]
    return snapshot.model_copy(update={"flows": new_flows})


def _ab_test_for_create(data: dict[str, Any]) -> list[Any]:
    """Prepare an A/B test's inner actions for ``POST /api/flows``; return their data dicts.

    The main action and each variation are actions of their own: they get temporary ids
    (and ``allocations`` is re-keyed to match), and they are forced to draft like any other
    action. Fields the API marks "not allowed on create", and those that point at the source
    flow's experiment, are dropped.
    """
    for key in ("experiment_status", "concluded_experiment_id", "winning_variation_id"):
        data.pop(key, None)
    inner: list[dict[str, Any]] = []
    main = data.get("main_action")
    if isinstance(main, dict):
        inner.append(main)
    experiment = data.get("current_experiment")
    renamed: dict[str, str] = {}
    if isinstance(experiment, dict):
        experiment.pop("id", None)
        experiment.pop("started", None)
        inner += [v for v in experiment.get("variations") or [] if isinstance(v, dict)]
    for sub in inner:
        old = sub.pop("id", None)
        if old is not None:
            renamed[str(old)] = f"wt-{old}"
            sub["temporary_id"] = renamed[str(old)]
    if isinstance(experiment, dict) and isinstance(experiment.get("allocations"), dict):
        experiment["allocations"] = {
            renamed.get(str(k), k): v for k, v in experiment["allocations"].items()
        }
    return [sub.get("data") for sub in inner]


def to_create_definition(
    definition: Mapping[str, Any], *, force_draft: bool = True
) -> dict[str, Any]:
    """Convert a fetched definition into one acceptable by ``POST /api/flows``.

    New objects must use ``temporary_id`` instead of ``id`` (per the API reference); links and
    ``entry_action_id`` are remapped accordingly. Message ids belong to the source flow and
    are dropped so Klaviyo creates new messages.

    ``force_draft`` sets every action status to ``draft``. The create endpoint takes no flow
    status, so this is what guarantees that a copy cannot message real customers.

    Raises ``ValueError`` if any part of the flow is unreadable: half a flow is not a copy.
    """
    if problem := definition_problem(definition):
        raise ValueError(f"This flow cannot be copied: {problem}")
    out = copy.deepcopy(dict(definition))
    mapping: dict[str, str] = {}
    for index, action in enumerate(out.get("actions", [])):
        old = str(action.pop("id", None) or action.get("temporary_id") or f"a{index}")
        mapping[old] = f"wt-{old}"
        action["temporary_id"] = mapping[old]

    def remap(value: Any) -> Any:
        return mapping.get(str(value), value) if value is not None else None

    for action in out.get("actions", []):
        links = action.get("links")
        if isinstance(links, dict):
            for key in ("next", "next_if_true", "next_if_false"):
                if key in links:
                    links[key] = remap(links[key])
        data = action.get("data")
        if isinstance(data, dict):
            holders: list[Any] = [data]
            if action.get("type") == "ab-test":
                holders += _ab_test_for_create(data)
            for holder in holders:
                if not isinstance(holder, dict):
                    continue
                message = holder.get("message")
                if isinstance(message, dict):
                    message.pop("id", None)
                if force_draft and "status" in holder:
                    holder["status"] = "draft"
            for branch in data.get("branches") or []:
                if isinstance(branch.get("links"), dict):
                    branch["links"]["next"] = remap(branch["links"].get("next"))
    out["entry_action_id"] = remap(out.get("entry_action_id"))
    return out

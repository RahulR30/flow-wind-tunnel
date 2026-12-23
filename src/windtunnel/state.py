"""Runtime state of synthetic profiles during a simulation."""

from __future__ import annotations

import bisect
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

EmailConsent = Literal["subscribed", "never_subscribed", "unsubscribed", "suppressed"]
SmsConsent = Literal["subscribed", "never_subscribed", "unsubscribed"]


@dataclass(frozen=True, slots=True)
class Event:
    """A tracked event (Klaviyo: an event of a metric) on a profile."""

    time: int  # unix seconds, UTC
    metric_id: str
    properties: Mapping[str, Any] = field(default_factory=dict)
    seq: int = 0  # tie-breaker that preserves insertion order at equal timestamps


@dataclass(frozen=True, slots=True)
class Delivery:
    """A message the simulator decided would reach the profile."""

    time: int
    profile_id: str
    channel: str
    source: Literal["flow", "campaign"]
    source_id: str  # flow id or campaign id
    action_id: str | None
    label: str
    transactional: bool = False


@dataclass(slots=True)
class ProfileState:
    id: str
    email: str | None = None
    phone_number: str | None = None
    first_name: str | None = None
    last_name: str | None = None
    timezone: str = "America/New_York"
    properties: dict[str, Any] = field(default_factory=dict)
    email_consent: EmailConsent = "never_subscribed"
    sms_consent: SmsConsent = "never_subscribed"
    lists: dict[str, int] = field(default_factory=dict)  # list id -> joined at
    segments: dict[str, int] = field(default_factory=dict)  # segment id -> joined at
    events: list[Event] = field(default_factory=list)
    deliveries: list[Delivery] = field(default_factory=list)
    flow_entries: dict[str, list[int]] = field(default_factory=dict)
    active_runs: dict[str, int] = field(default_factory=dict)  # flow id -> open run count
    _event_times: list[tuple[int, int]] = field(default_factory=list, repr=False)

    # --- events -----------------------------------------------------------------------
    def add_event(self, event: Event) -> None:
        key = (event.time, event.seq)
        index = bisect.bisect_right(self._event_times, key)
        self._event_times.insert(index, key)
        self.events.insert(index, event)

    def events_of(self, metric_id: str, start: int | None, end: int) -> list[Event]:
        """Events of a metric with start <= time <= end (start None = all time)."""
        return [
            e
            for e in self.events
            if e.metric_id == metric_id and e.time <= end and (start is None or e.time >= start)
        ]

    # --- consent ----------------------------------------------------------------------
    def can_receive_marketing(self, channel: str) -> bool:
        """Klaviyo's can_receive_marketing, per the consent schema in the 2026-10-15 spec.

        Email: subscribed and never-subscribed profiles can receive marketing; unsubscribed
        and suppressed cannot. SMS: only subscribed. Push / WhatsApp are not modeled and are
        treated as reachable (flagged in docs/SEMANTICS.md).
        """
        if channel == "email":
            return self.email is not None and self.email_consent in (
                "subscribed",
                "never_subscribed",
            )
        if channel == "sms":
            return self.phone_number is not None and self.sms_consent == "subscribed"
        return True

    # --- property access --------------------------------------------------------------
    def get_property(self, path: str) -> Any:
        """Resolve a Klaviyo profile-property path.

        Built-in fields are addressed by name (``email``, ``first_name``); custom properties
        as ``properties['key']`` (per the ProfilePropertyCondition description in the spec).
        """
        if path.startswith("properties[") and path.endswith("]"):
            key = path[len("properties[") : -1].strip("'\"")
            return self.properties.get(key)
        builtin = {
            "email": self.email,
            "phone_number": self.phone_number,
            "first_name": self.first_name,
            "last_name": self.last_name,
        }
        if path in builtin:
            return builtin[path]
        return self.properties.get(path)

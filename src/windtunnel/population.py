"""Synthetic customer populations.

Profiles are generated from a small set of behavioural personas with explicit, documented
probabilities. Everything is driven by a seeded ``random.Random`` so a (snapshot, seed) pair
always produces the same scenario. All emails use the reserved ``example.com`` domain and no
real personal data is involved.

The defaults model a typical online store funnel (view -> add to cart -> checkout -> order).
They are assumptions, not measurements: every number lives in ``PopulationConfig`` so users
can calibrate it to their own analytics, and the report runs several seeds to show variance.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from windtunnel.engine import AddToList, Scenario, SetProperty, Stimulus, TrackEvent
from windtunnel.snapshot import AccountSnapshot
from windtunnel.state import ProfileState

FIRST_NAMES = [
    "Maya",
    "Liam",
    "Ava",
    "Noah",
    "Zoe",
    "Ethan",
    "Priya",
    "Mateo",
    "Hana",
    "Omar",
    "Chloe",
    "Jonas",
    "Ines",
    "Kofi",
    "Lena",
    "Ravi",
    "Sofia",
    "Theo",
    "Yara",
    "Diego",
]
TIMEZONES = [
    ("America/New_York", 0.45),
    ("America/Chicago", 0.2),
    ("America/Denver", 0.1),
    ("America/Los_Angeles", 0.25),
]
PRODUCTS = [
    ("Ridgeline Rain Shell", "Jackets", 189.0),
    ("Summit Down Parka", "Jackets", 249.0),
    ("Trail Runner 2", "Footwear", 139.0),
    ("Merino Base Layer", "Layers", 79.0),
    ("Canyon Daypack 24L", "Packs", 119.0),
    ("Alpine Beanie", "Accessories", 29.0),
]


@dataclass(frozen=True, slots=True)
class Persona:
    name: str
    weight: float
    subscribe_prob: float  # joins the newsletter list during the window
    sessions: tuple[int, int]  # browsing sessions in the window (inclusive range)
    add_to_cart_prob: float  # per session
    checkout_prob: float  # given add to cart
    order_prob: float  # given checkout
    prior_orders: tuple[int, int] = (0, 0)  # orders before the window (history)
    email_consent: str = "subscribed"


DEFAULT_PERSONAS: tuple[Persona, ...] = (
    Persona(
        "window-shopper", 0.35, 0.25, (1, 4), 0.10, 0.30, 0.40, email_consent="never_subscribed"
    ),
    Persona("considerer", 0.30, 0.55, (2, 5), 0.35, 0.50, 0.45),
    Persona("decisive-buyer", 0.15, 0.40, (1, 2), 0.80, 0.85, 0.85),
    Persona("loyal-customer", 0.15, 0.10, (2, 6), 0.45, 0.70, 0.75, prior_orders=(1, 4)),
    Persona("unsubscribed", 0.05, 0.0, (1, 3), 0.25, 0.50, 0.50, email_consent="unsubscribed"),
)


@dataclass(frozen=True, slots=True)
class PopulationConfig:
    size: int = 500
    seed: int = 7
    personas: tuple[Persona, ...] = DEFAULT_PERSONAS
    newsletter_list: str = "Newsletter"  # falls back to a live flow's trigger list
    birthday_property: str = "birthday"
    birthday_prob: float = 0.3
    sms_opt_in_prob: float = 0.35  # share of profiles with a phone number and SMS consent
    active_hours: tuple[int, int] = (8, 23)  # local hours people browse
    extra: dict[str, Any] = field(default_factory=dict)


def _pick_weighted[T](rng: random.Random, items: list[tuple[T, float]]) -> T:
    total = sum(w for _, w in items)
    x = rng.random() * total
    for item, weight in items:
        x -= weight
        if x <= 0:
            return item
    return items[-1][0]


def _local_time(rng: random.Random, day_start: int, tz: ZoneInfo, hours: tuple[int, int]) -> int:
    base = datetime.fromtimestamp(day_start, tz)
    hour = rng.randint(hours[0], hours[1] - 1)
    return int(base.replace(hour=hour, minute=rng.randint(0, 59), second=0).timestamp())


def signup_list_id(snapshot: AccountSnapshot, name: str = "Newsletter") -> str | None:
    """The list synthetic shoppers join: the one called ``name`` if the account has it.

    Otherwise the list that triggers a live list-triggered flow (a real account's signup list
    is rarely called "Newsletter", and without this its welcome flow would never run). If
    several lists trigger flows, the first flow in the snapshot decides.
    """
    named = next((lst.id for lst in snapshot.lists if lst.name == name), None)
    if named:
        return named
    known = {lst.id for lst in snapshot.lists}
    for flow in snapshot.flows:
        if flow.status != "live":
            continue
        triggers = flow.definition.get("triggers")
        for trig in triggers if isinstance(triggers, list) else []:
            if not isinstance(trig, dict):
                continue
            if trig.get("type") == "list" and str(trig.get("id")) in known:
                return str(trig["id"])
    return None


def generate_population(
    snapshot: AccountSnapshot, start: int, days: int, config: PopulationConfig
) -> Scenario:
    """Generate a deterministic synthetic scenario for ``snapshot``."""
    rng = random.Random(config.seed)
    m = {
        name: snapshot.metric_id(name)
        for name in ("Viewed Product", "Added to Cart", "Started Checkout", "Placed Order")
    }
    missing = [name for name, mid in m.items() if mid is None]
    if missing:
        raise ValueError(f"Snapshot lacks metrics required by the e-commerce personas: {missing}")
    viewed, added, checkout, placed = (
        str(m[k]) for k in ("Viewed Product", "Added to Cart", "Started Checkout", "Placed Order")
    )
    newsletter = signup_list_id(snapshot, config.newsletter_list)

    profiles: list[ProfileState] = []
    stimuli: list[Stimulus] = []
    history: list[TrackEvent] = []
    personas = [(p, p.weight) for p in config.personas]

    for i in range(config.size):
        persona = _pick_weighted(rng, personas)
        tz_name = _pick_weighted(rng, list(TIMEZONES))
        tz = ZoneInfo(tz_name)
        first = FIRST_NAMES[i % len(FIRST_NAMES)]
        pid = f"syn-{i:05d}"
        profile = ProfileState(
            id=pid,
            email=f"{first.lower()}.{i:05d}@example.com",
            first_name=first,
            timezone=tz_name,
            email_consent=persona.email_consent,  # type: ignore[arg-type]
            properties={"persona": persona.name},
        )
        if rng.random() < config.sms_opt_in_prob:
            # 555-0100..0199 numbers are reserved for fictional use.
            profile.phone_number = (
                f"+1{rng.choice(['212', '312', '415', '617', '720'])}55501{i % 100:02d}"
            )
            profile.sms_consent = "subscribed"
        if rng.random() < config.birthday_prob:
            b_month, b_day = rng.randint(1, 12), rng.randint(1, 28)
            profile.properties[config.birthday_property] = f"1990-{b_month:02d}-{b_day:02d}"
        profiles.append(profile)

        for k in range(rng.randint(*persona.prior_orders)):
            t = start - rng.randint(5, 200) * 86400 - k
            history.append(TrackEvent(t, pid, placed, _order_props(rng)))

        if newsletter and persona.subscribe_prob and rng.random() < persona.subscribe_prob:
            day = start + rng.randrange(days) * 86400
            stimuli.append(
                AddToList(_local_time(rng, day, tz, config.active_hours), pid, newsletter)
            )

        for _ in range(rng.randint(*persona.sessions)):
            day = start + rng.randrange(days) * 86400
            t = _local_time(rng, day, tz, config.active_hours)
            product = rng.choice(PRODUCTS)
            props = {"ProductName": product[0], "Categories": [product[1]], "$value": product[2]}
            for _ in range(rng.randint(1, 3)):
                stimuli.append(TrackEvent(t, pid, viewed, props))
                t += rng.randint(30, 600)
            if rng.random() >= persona.add_to_cart_prob:
                continue
            t += rng.randint(60, 1800)
            stimuli.append(TrackEvent(t, pid, added, {**props, "ItemCount": 1}))
            if rng.random() >= persona.checkout_prob:
                continue
            # Checkout often happens later: same session or a return visit within ~2 days.
            t += rng.choice([rng.randint(120, 1800), rng.randint(3600, 48 * 3600)])
            stimuli.append(TrackEvent(t, pid, checkout, {**props, "ItemCount": 1}))
            if rng.random() >= persona.order_prob:
                continue
            t += rng.choice([rng.randint(60, 900), rng.randint(2 * 3600, 30 * 3600)])
            stimuli.append(TrackEvent(t, pid, placed, {**props, "ItemCount": 1}))

    stimuli.sort(key=_stimulus_key)
    return Scenario(
        profiles=profiles,
        stimuli=stimuli,
        history=history,
        description=f"{config.size} synthetic profiles over {days} days (seed {config.seed})",
    )


def _order_props(rng: random.Random) -> dict[str, Any]:
    product = rng.choice(PRODUCTS)
    return {"ProductName": product[0], "Categories": [product[1]], "$value": product[2]}


def _stimulus_key(s: Stimulus) -> tuple[int, str]:
    return (s.time, getattr(s, "profile_id", ""))


def maya_scenario(snapshot: AccountSnapshot, start: int) -> tuple[ProfileState, list[Stimulus]]:
    """The storytelling profile used in the demo: one ordinary, very busy day.

    09:05 joins the newsletter; 09:12 browses a parka; 10:40 adds it to cart; 11:30 starts
    checkout; does not buy until the next evening.
    """
    tz = ZoneInfo("America/New_York")
    day = datetime.fromtimestamp(start, tz).replace(hour=0, minute=0, second=0)

    def at(h: int, mi: int, d: int = 0) -> int:
        return int(day.replace(hour=h, minute=mi).timestamp()) + d * 86400

    ids = {
        n: str(snapshot.metric_id(n))
        for n in ("Viewed Product", "Added to Cart", "Started Checkout", "Placed Order")
    }
    newsletter = signup_list_id(snapshot)
    parka = {"ProductName": "Summit Down Parka", "Categories": ["Jackets"], "$value": 249.0}
    profile = ProfileState(
        id="maya",
        email="maya@example.com",
        first_name="Maya",
        timezone="America/New_York",
        email_consent="subscribed",
        properties={"persona": "storyteller"},
    )
    stimuli: list[Stimulus] = []
    if newsletter:
        stimuli.append(AddToList(at(9, 5), "maya", newsletter))
    stimuli += [
        TrackEvent(at(9, 12), "maya", ids["Viewed Product"], parka),
        TrackEvent(at(10, 40), "maya", ids["Added to Cart"], {**parka, "ItemCount": 1}),
        TrackEvent(at(11, 30), "maya", ids["Started Checkout"], {**parka, "ItemCount": 1}),
        TrackEvent(at(19, 45, d=1), "maya", ids["Placed Order"], {**parka, "ItemCount": 1}),
        SetProperty(at(9, 5), "maya", "signup_source", "homepage-popup"),
    ]
    return profile, stimuli


def with_storyteller(snapshot: AccountSnapshot, scenario: Scenario, start: int) -> Scenario:
    profile, stimuli = maya_scenario(snapshot, start + 86400)
    merged = sorted([*scenario.stimuli, *stimuli], key=_stimulus_key)
    return Scenario(
        [profile, *scenario.profiles], merged, scenario.history, scenario.description + " + Maya"
    )

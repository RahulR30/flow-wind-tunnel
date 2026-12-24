"""Klaviyo API access through Klaviyo's official Python SDK (``klaviyo-api``, revision 2026-10-15).

Scope is deliberately small: read what the simulator needs, and write back fixes.

* Reads use the SDK's dictionary mode, so flow definitions arrive exactly as Klaviyo sends
  them. The simulator stores them unchanged, which keeps write-back lossless.
* Writes go through the SDK's typed request models (``FlowActionUpdateQuery``,
  ``FlowCreateQuery``). Tests check that converting a definition into those models changes
  nothing, including fields the SDK does not know about.
* Auth: private API key from the KLAVIYO_API_KEY environment variable (never logged).
  Scopes: flows:read, segments:read, metrics:read, lists:read; flows:write for apply;
  events:write for ``track`` (test events on your own profiles, see docs/VERIFY.md).
* Rate limits: the SDK retries 429/5xx (honouring Retry-After); on top of that, calls are
  paced to each endpoint's published limits so they rarely reach a 429 at all.
* Proxies: the SDK does not read proxy settings from the environment, so HTTPS_PROXY /
  NO_PROXY and SSL_CERT_FILE / REQUESTS_CA_BUNDLE are passed to it here.
"""

from __future__ import annotations

import json
import os
import time
import urllib.request
from collections import deque
from collections.abc import Callable, Iterator, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import urllib3

from windtunnel.fixes import to_create_definition
from windtunnel.snapshot import AccountSnapshot, FlowRef, ListRef, MetricRef, SegmentRef

API_REVISION = "2026-10-15"
BASE_URL = "https://a.klaviyo.com"

# Published limits (OpenAPI 2026-10-15): (burst per second, steady per minute)
RATE_LIMITS: Mapping[str, tuple[int, int]] = {
    "flows-read": (3, 60),
    "flows-write": (1, 15),  # POST /api/flows; also 100/day
    "flow-actions-write": (3, 60),
    "events-write": (350, 3500),
    "default": (10, 150),
}


class KlaviyoError(RuntimeError):
    """An API or network failure. ``status`` is the HTTP status, or 0 if none was received."""

    def __init__(self, status: int, detail: str) -> None:
        super().__init__(f"Klaviyo API error {status}: {detail}" if status else detail)
        self.status = status


class RateLimiter:
    """Sliding-window limiter enforcing both a per-second and a per-minute budget."""

    def __init__(
        self,
        per_second: int,
        per_minute: int,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.per_second, self.per_minute = per_second, per_minute
        self.clock, self.sleep = clock, sleep
        self.calls: deque[float] = deque()

    def acquire(self) -> None:
        while True:
            now = self.clock()
            while self.calls and now - self.calls[0] >= 60:
                self.calls.popleft()
            last_second = sum(1 for t in self.calls if now - t < 1)
            if len(self.calls) < self.per_minute and last_second < self.per_second:
                self.calls.append(now)
                return
            oldest_relevant = (
                self.calls[0] + 60
                if len(self.calls) >= self.per_minute
                else next(t for t in self.calls if now - t < 1) + 1
            )
            self.sleep(max(0.01, oldest_relevant - now))


def _sdk() -> tuple[Any, Any, str]:
    try:
        import klaviyo_api
        import openapi_client
        from openapi_client.api_arg_options import USE_DICTIONARY_FOR_RESPONSE_DATA
    except ImportError as exc:  # pragma: no cover - it is a core dependency
        raise KlaviyoError(0, "The klaviyo-api package is not installed (uv sync).") from exc
    return klaviyo_api, openapi_client, USE_DICTIONARY_FOR_RESPONSE_DATA


class KlaviyoClient:
    def __init__(
        self,
        api_key: str | None = None,
        *,
        base_url: str = BASE_URL,
        max_retries: int = 5,
        max_delay: int = 60,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        key = api_key or os.environ.get("KLAVIYO_API_KEY")
        if not key:
            raise KlaviyoError(0, "No API key. Set KLAVIYO_API_KEY to a private API key.")
        klaviyo_api, openapi_client, use_dict = _sdk()
        self._models = openapi_client.models
        self._api_exception = openapi_client.exceptions.ApiException
        self._sdk = klaviyo_api.KlaviyoAPI(
            api_key=key,
            max_retries=max_retries,
            max_delay=max_delay,
            test_host="" if base_url == BASE_URL else base_url,
            options={use_dict: True},
        )
        self._configure_network(openapi_client, base_url, use_dict)
        self._limiters = {k: RateLimiter(b, s, sleep=sleep) for k, (b, s) in RATE_LIMITS.items()}

    def _configure_network(self, openapi_client: Any, base_url: str, use_dict: str) -> None:
        """Give the SDK the proxy and CA bundle that the environment specifies.

        The SDK builds its connection pool when its ApiClient is created, so the client is
        rebuilt (with the same revision header) when anything changes.
        """
        config = self._sdk.configuration
        changed = False
        url = urlsplit(base_url)
        proxy = urllib.request.getproxies().get(url.scheme)
        if proxy and not urllib.request.proxy_bypass(url.hostname or ""):
            config.proxy = proxy
            changed = True
        ca = os.environ.get("SSL_CERT_FILE") or os.environ.get("REQUESTS_CA_BUNDLE")
        if ca and Path(ca).exists():
            config.ssl_ca_cert = ca
            changed = True
        if changed:
            api_client = openapi_client.ApiClient(config, options={use_dict: True})
            api_client.default_headers["revision"] = API_REVISION
            self._sdk.api_client = api_client
        self._sdk.api_client.user_agent = "flow-wind-tunnel/0.1 (klaviyo-api SDK)"

    def close(self) -> None:
        self._sdk.api_client.rest_client.pool_manager.clear()

    def __enter__(self) -> KlaviyoClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    # -- transport --------------------------------------------------------------------
    def _call(self, family: str, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        self._limiters.get(family, self._limiters["default"]).acquire()
        try:
            return fn(*args, **kwargs)
        except self._api_exception as exc:
            raise KlaviyoError(int(exc.status or 0), _error_detail(exc.body)) from exc
        except urllib3.exceptions.HTTPError as exc:  # DNS, TLS, proxy, connection refused
            raise KlaviyoError(0, f"Could not reach Klaviyo ({type(exc).__name__}): {exc}") from exc

    def _paginate(
        self, fn: Callable[..., Any], family: str = "default", **params: Any
    ) -> Iterator[dict[str, Any]]:
        cursor: str | None = None
        while True:
            page = {"page_cursor": cursor} if cursor else {}
            body: dict[str, Any] = self._call(family, fn, **params, **page)
            yield from body.get("data") or []
            cursor = _next_cursor((body.get("links") or {}).get("next"))
            if not cursor:
                return

    # -- reads ------------------------------------------------------------------------
    def metrics(self) -> list[MetricRef]:
        return [
            MetricRef(id=m["id"], name=m["attributes"]["name"])
            for m in self._paginate(self._sdk.Metrics.get_metrics)
        ]

    def lists(self) -> list[ListRef]:
        return [
            ListRef(id=x["id"], name=x["attributes"]["name"])
            for x in self._paginate(self._sdk.Lists.get_lists)
        ]

    def segments(self) -> list[SegmentRef]:
        return [
            SegmentRef(
                id=s["id"],
                name=s["attributes"].get("name") or s["id"],
                definition=s["attributes"].get("definition"),
            )
            for s in self._paginate(
                self._sdk.Segments.get_segments, fields_segment=["name", "definition"]
            )
        ]

    def flow_summaries(self) -> list[dict[str, Any]]:
        return list(
            self._paginate(
                self._sdk.Flows.get_flows,
                "flows-read",
                filter="equals(archived,false)",
                fields_flow=["name", "status", "trigger_type"],
            )
        )

    def flow(self, flow_id: str) -> FlowRef:
        body = self._call(
            "flows-read", self._sdk.Flows.get_flow, flow_id, additional_fields_flow=["definition"]
        )
        data = body["data"]
        attrs = data["attributes"]
        return FlowRef(
            id=data["id"],
            name=attrs.get("name") or data["id"],
            status=attrs.get("status") or "draft",
            definition=attrs.get("definition") or {},
        )

    def pull_snapshot(
        self,
        account_name: str = "Klaviyo account",
        timezone: str = "America/New_York",
        on_progress: Callable[[str], None] | None = None,
    ) -> AccountSnapshot:
        say = on_progress or (lambda _msg: None)
        say("metrics")
        metrics = self.metrics()
        say("lists")
        lists = self.lists()
        say("segments")
        segments = self.segments()
        flows = []
        for summary in self.flow_summaries():
            say(f"flow {summary['attributes'].get('name')}")
            flows.append(self.flow(summary["id"]))
        return AccountSnapshot(
            account_name=account_name,
            timezone=timezone,
            api_revision=API_REVISION,
            metrics=metrics,
            lists=lists,
            segments=segments,
            flows=flows,
        )

    # -- writes -----------------------------------------------------------------------
    @staticmethod
    def update_payload(action_id: str, definition: Mapping[str, Any]) -> dict[str, Any]:
        """Body of ``PATCH /api/flow-actions/{id}`` for a full action definition."""
        clean = {k: v for k, v in definition.items() if k != "temporary_id"}
        return {
            "data": {"type": "flow-action", "id": action_id, "attributes": {"definition": clean}}
        }

    @staticmethod
    def create_payload(name: str, definition: Mapping[str, Any]) -> dict[str, Any]:
        """Body of ``POST /api/flows`` (a copy whose actions are all in draft)."""
        return {
            "data": {
                "type": "flow",
                "attributes": {"name": name, "definition": to_create_definition(definition)},
            }
        }

    def update_flow_action(self, action_id: str, definition: Mapping[str, Any]) -> dict[str, Any]:
        query = self._models.FlowActionUpdateQuery.from_dict(
            self.update_payload(action_id, definition)
        )
        result: dict[str, Any] | None = self._call(
            "flow-actions-write", self._sdk.Flows.update_flow_action, action_id, query
        )
        return result or {}

    def create_flow(self, name: str, definition: Mapping[str, Any]) -> dict[str, Any]:
        query = self._models.FlowCreateQuery.from_dict(self.create_payload(name, definition))
        result: dict[str, Any] | None = self._call(
            "flows-write", self._sdk.Flows.create_flow, query
        )
        return result or {}

    @staticmethod
    def event_payload(
        email: str,
        metric: str,
        properties: Mapping[str, Any] | None = None,
        *,
        time: datetime | None = None,
        unique_id: str | None = None,
        backfill: bool = False,
        profile_properties: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Body of ``POST /api/events``. ``backfill`` records the event without triggering flows.

        ``profile_properties`` are set on the profile along with the event (the endpoint
        creates or updates the profile), which needs no profiles scope.
        """
        profile: dict[str, Any] = {"email": email}
        if profile_properties:
            profile["properties"] = dict(profile_properties)
        attrs: dict[str, Any] = {
            "properties": dict(properties or {}),
            "metric": {"data": {"type": "metric", "attributes": {"name": metric}}},
            "profile": {"data": {"type": "profile", "attributes": profile}},
        }
        if time is not None:
            attrs["time"] = time.isoformat()
        if unique_id is not None:
            attrs["unique_id"] = unique_id
        if backfill:
            attrs["backfill"] = True
        return {"data": {"type": "event", "attributes": attrs}}

    def create_event(
        self,
        email: str,
        metric: str,
        properties: Mapping[str, Any] | None = None,
        *,
        time: datetime | None = None,
        unique_id: str | None = None,
        backfill: bool = False,
        profile_properties: Mapping[str, Any] | None = None,
    ) -> None:
        payload = self.event_payload(
            email,
            metric,
            properties,
            time=time,
            unique_id=unique_id,
            backfill=backfill,
            profile_properties=profile_properties,
        )
        query = self._models.EventCreateQueryV2.from_dict(payload)
        self._call("events-write", self._sdk.Events.create_event, query)


def _next_cursor(next_url: str | None) -> str | None:
    """The ``page[cursor]`` value of a JSON:API ``links.next`` URL."""
    if not next_url:
        return None
    values = parse_qs(urlsplit(next_url).query).get("page[cursor]")
    return values[0] if values else None


def _error_detail(body: Any) -> str:
    text = body.decode("utf-8", "replace") if isinstance(body, bytes) else str(body or "")
    try:
        errors = json.loads(text).get("errors") or []
        return "; ".join(str(e.get("detail") or e.get("title")) for e in errors) or text[:300]
    except (ValueError, AttributeError):
        return text[:300]

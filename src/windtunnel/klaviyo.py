"""Minimal, well-behaved client for the Klaviyo REST API (revision 2026-10-15).

Scope is deliberately small: read what the simulator needs, and write back fixes.

* Auth: private API key from the KLAVIYO_API_KEY environment variable (never logged).
  Required scopes: flows:read, segments:read, metrics:read, lists:read; flows:write for apply.
* Rate limits: client-side pacing per endpoint family using the published limits, plus
  retry with Retry-After on 429 and backoff on 5xx.
* Pagination: follows JSON:API ``links.next``.
"""

from __future__ import annotations

import os
import time
from collections import deque
from collections.abc import Callable, Iterator, Mapping
from typing import Any

import httpx

from windtunnel.fixes import to_create_definition
from windtunnel.snapshot import AccountSnapshot, FlowRef, ListRef, MetricRef, SegmentRef

API_REVISION = "2026-10-15"
BASE_URL = "https://a.klaviyo.com"

# Published limits (OpenAPI 2026-10-15): (burst per second, steady per minute)
RATE_LIMITS: Mapping[str, tuple[int, int]] = {
    "flows-read": (3, 60),
    "flows-write": (1, 15),  # POST /api/flows; also 100/day
    "flow-actions-write": (3, 60),
    "default": (10, 150),
}


class KlaviyoError(RuntimeError):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(f"Klaviyo API error {status}: {detail}")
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


class KlaviyoClient:
    def __init__(
        self,
        api_key: str | None = None,
        *,
        base_url: str = BASE_URL,
        transport: httpx.BaseTransport | None = None,
        max_retries: int = 5,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        key = api_key or os.environ.get("KLAVIYO_API_KEY")
        if not key:
            raise KlaviyoError(0, "No API key. Set KLAVIYO_API_KEY to a private API key.")
        self._http = httpx.Client(
            base_url=base_url,
            transport=transport,
            timeout=httpx.Timeout(30.0),
            headers={
                "Authorization": f"Klaviyo-API-Key {key}",
                "revision": API_REVISION,
                "Accept": "application/vnd.api+json",
                "Content-Type": "application/vnd.api+json",
                "User-Agent": "flow-wind-tunnel/0.1",
            },
        )
        self._max_retries = max_retries
        self._sleep = sleep
        self._limiters = {k: RateLimiter(b, s, sleep=sleep) for k, (b, s) in RATE_LIMITS.items()}

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> KlaviyoClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    # -- transport --------------------------------------------------------------------
    def _request(
        self, method: str, url: str, family: str = "default", **kwargs: Any
    ) -> dict[str, Any]:
        limiter = self._limiters.get(family, self._limiters["default"])
        for attempt in range(self._max_retries + 1):
            limiter.acquire()
            response = self._http.request(method, url, **kwargs)
            if response.status_code == 429 or response.status_code >= 500:
                if attempt == self._max_retries:
                    break
                retry_after = response.headers.get("Retry-After")
                delay = float(retry_after) if retry_after else min(30.0, 2.0**attempt)
                self._sleep(delay)
                continue
            if response.status_code >= 400:
                raise KlaviyoError(response.status_code, _error_detail(response))
            if response.status_code == 204 or not response.content:
                return {}
            body: dict[str, Any] = response.json()
            return body
        raise KlaviyoError(response.status_code, _error_detail(response))

    def _paginate(
        self, url: str, params: Mapping[str, str], family: str = "default"
    ) -> Iterator[dict[str, Any]]:
        next_url: str | None = url
        next_params: Mapping[str, str] | None = params
        while next_url:
            body = self._request("GET", next_url, family, params=next_params)
            yield from body.get("data", [])
            next_url = (body.get("links") or {}).get("next")
            next_params = None  # the next link already carries the query string

    # -- reads ------------------------------------------------------------------------
    def metrics(self) -> list[MetricRef]:
        return [
            MetricRef(id=m["id"], name=m["attributes"]["name"])
            for m in self._paginate("/api/metrics", {})
        ]

    def lists(self) -> list[ListRef]:
        return [
            ListRef(id=x["id"], name=x["attributes"]["name"])
            for x in self._paginate("/api/lists", {})
        ]

    def segments(self) -> list[SegmentRef]:
        params = {"fields[segment]": "name,definition"}
        return [
            SegmentRef(
                id=s["id"],
                name=s["attributes"].get("name") or s["id"],
                definition=s["attributes"].get("definition"),
            )
            for s in self._paginate("/api/segments", params)
        ]

    def flow_summaries(self) -> list[dict[str, Any]]:
        params = {"filter": "equals(archived,false)", "fields[flow]": "name,status,trigger_type"}
        return list(self._paginate("/api/flows", params, "flows-read"))

    def flow(self, flow_id: str) -> FlowRef:
        body = self._request(
            "GET",
            f"/api/flows/{flow_id}",
            "flows-read",
            params={"additional-fields[flow]": "definition"},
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
    def update_flow_action(self, action_id: str, definition: Mapping[str, Any]) -> dict[str, Any]:
        """PATCH /api/flow-actions/{id} with a full action definition."""
        clean = {k: v for k, v in definition.items() if k not in ("temporary_id",)}
        payload = {
            "data": {"type": "flow-action", "id": action_id, "attributes": {"definition": clean}}
        }
        return self._request(
            "PATCH", f"/api/flow-actions/{action_id}", "flow-actions-write", json=payload
        )

    def create_flow(self, name: str, definition: Mapping[str, Any]) -> dict[str, Any]:
        """POST /api/flows. The new flow is created from a temporary-id definition."""
        payload = {
            "data": {
                "type": "flow",
                "attributes": {"name": name, "definition": to_create_definition(definition)},
            }
        }
        return self._request("POST", "/api/flows", "flows-write", json=payload)


def _error_detail(response: httpx.Response) -> str:
    try:
        errors = response.json().get("errors") or []
        return (
            "; ".join(str(e.get("detail") or e.get("title")) for e in errors) or response.text[:300]
        )
    except ValueError:
        return response.text[:300]

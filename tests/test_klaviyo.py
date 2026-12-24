"""HTTP behaviour of the SDK-based Klaviyo client, against a local fake Klaviyo (no network).

The official SDK sends requests with urllib3, so instead of mocking a library these tests run
a tiny HTTP server on 127.0.0.1 and point the SDK at it. Each test queues the responses the
fake should return and then inspects the requests it actually received.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from typer.testing import CliRunner

from windtunnel import klaviyo
from windtunnel.cli import app
from windtunnel.klaviyo import (
    API_REVISION,
    KlaviyoClient,
    KlaviyoError,
    RateLimiter,
    _error_detail,
    _next_cursor,
)


@dataclass
class Seen:
    method: str
    path: str
    query: dict[str, list[str]]
    headers: dict[str, str]
    body: Any


@dataclass
class FakeKlaviyo:
    base_url: str
    queue: list[tuple[int, dict[str, str], Any]] = field(default_factory=list)
    routes: dict[str, tuple[int, Any]] = field(default_factory=dict)
    seen: list[Seen] = field(default_factory=list)

    def route(self, path: str, status: int, body: Any) -> None:
        """Answer every request for ``path`` the same way (checked before the queue)."""
        self.routes[path] = (status, body)

    def respond(self, status: int, body: Any = None, headers: dict[str, str] | None = None) -> None:
        self.queue.append((status, headers or {}, body))


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeKlaviyo]:
    for var in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        monkeypatch.delenv(var, raising=False)
    state: FakeKlaviyo

    class Handler(BaseHTTPRequestHandler):
        def _handle(self) -> None:
            url = urlsplit(self.path)
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            state.seen.append(
                Seen(
                    method=self.command,
                    path=url.path,
                    query=parse_qs(url.query),
                    headers={k.lower(): v for k, v in self.headers.items()},
                    body=json.loads(raw) if raw else None,
                )
            )
            if url.path in state.routes:
                status, body = state.routes[url.path]
                headers: dict[str, str] = {}
            else:
                status, headers, body = state.queue.pop(0) if state.queue else (500, {}, None)
            payload = b"" if body is None else json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/vnd.api+json")
            self.send_header("Content-Length", str(len(payload)))
            for k, v in headers.items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(payload)

        do_GET = do_POST = do_PATCH = _handle

        def log_message(self, *_: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    state = FakeKlaviyo(base_url=f"http://127.0.0.1:{server.server_address[1]}")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def client(fake: FakeKlaviyo) -> Iterator[KlaviyoClient]:
    with KlaviyoClient("pk_test_123", base_url=fake.base_url, max_retries=3, max_delay=1) as c:
        yield c


def test_requires_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("KLAVIYO_API_KEY", raising=False)
    with pytest.raises(KlaviyoError, match="KLAVIYO_API_KEY"):
        KlaviyoClient()


def test_headers_and_pagination(fake: FakeKlaviyo, client: KlaviyoClient) -> None:
    fake.respond(
        200,
        {
            "data": [{"id": "M1", "type": "metric", "attributes": {"name": "Placed Order"}}],
            "links": {"next": f"{fake.base_url}/api/metrics?page%5Bcursor%5D=abc"},
        },
    )
    fake.respond(
        200,
        {
            "data": [{"id": "M2", "type": "metric", "attributes": {"name": "Viewed Product"}}],
            "links": {"next": None},
        },
    )
    assert [m.id for m in client.metrics()] == ["M1", "M2"]
    first, second = fake.seen
    assert first.path == second.path == "/api/metrics"
    assert first.headers["revision"] == API_REVISION
    assert first.headers["authorization"] == "Klaviyo-API-Key pk_test_123"
    assert "page[cursor]" not in first.query
    assert second.query["page[cursor]"] == ["abc"]


def test_retries_429_then_succeeds(fake: FakeKlaviyo, client: KlaviyoClient) -> None:
    fake.respond(429, {"errors": [{"detail": "throttled"}]}, {"Retry-After": "0"})
    fake.respond(200, {"data": [], "links": {}})
    assert client.lists() == []
    assert len(fake.seen) == 2


def test_client_errors_surface_detail(fake: FakeKlaviyo, client: KlaviyoClient) -> None:
    fake.respond(403, {"errors": [{"detail": "missing scope flows:read"}]})
    with pytest.raises(KlaviyoError, match="missing scope flows:read") as err:
        client.flow("F1")
    assert err.value.status == 403
    assert len(fake.seen) == 1  # 4xx other than 429 is not retried


def test_get_flow_requests_definition(fake: FakeKlaviyo, client: KlaviyoClient) -> None:
    definition = {
        "triggers": [{"type": "list", "id": "L1"}],
        "actions": [],
        "entry_action_id": None,
        "future_field": {"kept": True},
    }
    fake.respond(
        200,
        {
            "data": {
                "id": "F1",
                "type": "flow",
                "attributes": {"name": "Cart", "status": "live", "definition": definition},
            }
        },
    )
    flow = client.flow("F1")
    assert flow.name == "Cart" and flow.status == "live"
    assert flow.definition == definition  # dictionary mode: exactly what Klaviyo sent
    assert fake.seen[0].path == "/api/flows/F1"
    assert fake.seen[0].query["additional-fields[flow]"] == ["definition"]


def test_flow_summaries_filter_unarchived(fake: FakeKlaviyo, client: KlaviyoClient) -> None:
    fake.respond(200, {"data": [], "links": {}})
    client.flow_summaries()
    query = fake.seen[0].query
    assert query["filter"] == ["equals(archived,false)"]
    assert query["fields[flow]"] == ["name,status,trigger_type"]


ACTION = {
    "id": "42",
    "type": "send-email",
    "links": {"next": None},
    "data": {
        "status": "live",
        "message": {"id": "msg1", "name": "Cart 1", "smart_sending_enabled": True},
        "brand_new_field": [1, 2],
    },
}


def test_patch_payload_is_sent_unchanged(fake: FakeKlaviyo, client: KlaviyoClient) -> None:
    fake.respond(200, {"data": {"id": "42", "type": "flow-action", "attributes": {}}})
    client.update_flow_action("42", ACTION)
    seen = fake.seen[0]
    assert (seen.method, seen.path) == ("PATCH", "/api/flow-actions/42")
    assert seen.body == KlaviyoClient.update_payload("42", ACTION)
    assert seen.body["data"]["attributes"]["definition"] == ACTION


def test_create_payload_is_a_draft_copy(fake: FakeKlaviyo, client: KlaviyoClient) -> None:
    fake.respond(201, {"data": {"id": "NEW", "type": "flow", "attributes": {}}})
    client.create_flow("Copy", {"triggers": [], "actions": [ACTION], "entry_action_id": "42"})
    seen = fake.seen[0]
    assert (seen.method, seen.path) == ("POST", "/api/flows")
    attrs = seen.body["data"]["attributes"]
    assert attrs["name"] == "Copy"
    assert attrs["definition"]["entry_action_id"] == "wt-42"
    created = attrs["definition"]["actions"][0]
    assert created["data"]["status"] == "draft"
    assert "id" not in created["data"]["message"]
    assert created["data"]["brand_new_field"] == [1, 2]


def test_create_event_payload(fake: FakeKlaviyo, client: KlaviyoClient) -> None:
    fake.respond(202, None)
    client.create_event("me@example.com", "Placed Order", {"$value": 249.0}, backfill=True)
    seen = fake.seen[0]
    assert (seen.method, seen.path) == ("POST", "/api/events")
    attrs = seen.body["data"]["attributes"]
    assert attrs["metric"]["data"]["attributes"]["name"] == "Placed Order"
    assert attrs["profile"]["data"]["attributes"]["email"] == "me@example.com"
    assert attrs["properties"] == {"$value": 249.0}
    assert attrs["backfill"] is True


def test_cli_track_parses_props(fake: FakeKlaviyo, monkeypatch: pytest.MonkeyPatch) -> None:
    fake.respond(202, None)
    _point_cli_at(monkeypatch, fake)
    args = ["track", "--email", "me@example.com", "--metric", "Viewed Product"]
    args += ["--prop", "ProductName=Summit Down Parka", "--prop", "$value=249"]
    args += ["--profile-prop", "birthday=2000-12-27"]
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 0, result.output
    attrs = fake.seen[0].body["data"]["attributes"]
    assert attrs["properties"] == {"ProductName": "Summit Down Parka", "$value": 249}
    assert not attrs.get("backfill")
    profile = attrs["profile"]["data"]["attributes"]
    assert profile["properties"] == {"birthday": "2000-12-27"}


def test_next_cursor_and_error_detail() -> None:
    assert _next_cursor(None) is None
    assert _next_cursor("https://a.klaviyo.com/api/flows?page%5Bcursor%5D=x%3D") == "x="
    assert _next_cursor("https://a.klaviyo.com/api/flows?sort=name") is None
    assert _error_detail(b'{"errors":[{"title":"Bad"}]}') == "Bad"
    assert _error_detail("not json") == "not json"
    assert _error_detail(None) == ""


def test_proxy_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in ("https_proxy", "NO_PROXY", "no_proxy"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:3128")
    with KlaviyoClient("pk_test_123") as c:
        assert c._sdk.configuration.proxy == "http://proxy.invalid:3128"
        assert c._sdk.api_client.default_headers["revision"] == API_REVISION


def test_rate_limiter_paces_bursts() -> None:
    now = [0.0]
    sleeps: list[float] = []

    def sleep(s: float) -> None:
        sleeps.append(s)
        now[0] += s

    limiter = RateLimiter(3, 60, clock=lambda: now[0], sleep=sleep)
    for _ in range(4):
        limiter.acquire()
    assert sleeps and now[0] >= 1.0  # 4th call in the same second had to wait


def test_unreachable_host_is_a_klaviyo_error() -> None:
    with (
        KlaviyoClient("pk_test_123", base_url="http://127.0.0.1:9", max_retries=1) as c,
        pytest.raises(KlaviyoError, match="Could not reach Klaviyo") as err,
    ):
        c.metrics()
    assert err.value.status == 0


def _point_cli_at(monkeypatch: pytest.MonkeyPatch, fake: FakeKlaviyo) -> None:
    real = klaviyo.KlaviyoClient

    def make(*_: Any, **__: Any) -> KlaviyoClient:
        return real("pk_test_123", base_url=fake.base_url, max_retries=1, max_delay=1)

    monkeypatch.setattr(klaviyo, "KlaviyoClient", make)


def test_cli_pull_end_to_end(
    fake: FakeKlaviyo, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    empty = {"data": [], "links": {"next": None}}
    fake.route(
        "/api/metrics",
        200,
        {"data": [{"id": "M1", "type": "metric", "attributes": {"name": "Placed Order"}}]},
    )
    fake.route("/api/lists", 200, empty)
    fake.route("/api/segments", 200, empty)
    fake.route(
        "/api/flows",
        200,
        {"data": [{"id": "F1", "type": "flow", "attributes": {"name": "Welcome"}}]},
    )
    definition = {
        "triggers": [{"type": "list", "id": "L1"}],
        "actions": [],
        "entry_action_id": None,
    }
    fake.route(
        "/api/flows/F1",
        200,
        {
            "data": {
                "id": "F1",
                "type": "flow",
                "attributes": {"name": "Welcome", "status": "draft", "definition": definition},
            }
        },
    )
    _point_cli_at(monkeypatch, fake)
    out = tmp_path / "snap.json"
    result = CliRunner().invoke(app, ["pull", "--out", str(out)])
    assert result.exit_code == 0, result.output
    snap = json.loads(out.read_text())
    assert [f["id"] for f in snap["flows"]] == ["F1"]
    assert snap["flows"][0]["definition"] == definition
    assert snap["metrics"] == [{"id": "M1", "name": "Placed Order"}]
    assert {s.method for s in fake.seen} == {"GET"}  # pull never writes


def test_cli_pull_bad_key_explains(fake: FakeKlaviyo, monkeypatch: pytest.MonkeyPatch) -> None:
    rejected = {"errors": [{"detail": "Incorrect authentication credentials."}]}
    fake.route("/api/metrics", 401, rejected)
    _point_cli_at(monkeypatch, fake)
    result = CliRunner().invoke(app, ["pull", "--out", "unused.json"])
    assert result.exit_code == 1
    assert "Incorrect authentication credentials" in result.output
    assert "private key" in result.output
    assert result.exception is None or isinstance(result.exception, SystemExit)


def _differences(sent: Any, back: Any, path: str = "") -> list[str]:
    """Where ``back`` differs from ``sent``. Dropping a key whose value is None is allowed."""
    if isinstance(sent, dict) and isinstance(back, dict):
        out: list[str] = []
        for k in sent.keys() | back.keys():
            if k not in back:
                if sent[k] is not None:
                    out.append(f"{path}/{k} dropped")
            elif k not in sent:
                out.append(f"{path}/{k} added")
            else:
                out += _differences(sent[k], back[k], f"{path}/{k}")
        return out
    if isinstance(sent, list) and isinstance(back, list) and len(sent) == len(back):
        return [
            d
            for i, (x, y) in enumerate(zip(sent, back, strict=True))
            for d in _differences(x, y, f"{path}[{i}]")
        ]
    return [] if sent == back else [f"{path}: {sent!r} -> {back!r}"]


def test_sdk_models_round_trip_every_demo_and_fixed_action(demo_snapshot: Any) -> None:
    """The SDK's typed write models must not change a definition, or a fix would be corrupted."""
    from openapi_client.models.flow_action_update_query import FlowActionUpdateQuery
    from openapi_client.models.flow_create_query import FlowCreateQuery

    from windtunnel.analysis import Policy
    from windtunnel.cli import _start
    from windtunnel.engine import SimConfig
    from windtunnel.plan import build_scenarios, plan_fixes

    start = _start(demo_snapshot, "2027-01-04")
    scenario = build_scenarios(demo_snapshot, start, 14, 300, [1])[0]
    plan = plan_fixes(demo_snapshot, scenario, SimConfig(start=start, days=14), Policy())
    assert plan.fixed_snapshot.flows

    checked = 0
    for snap in (demo_snapshot, plan.fixed_snapshot):
        for flow in snap.flows:
            for action in flow.definition["actions"]:
                body = KlaviyoClient.update_payload(str(action["id"]), action)
                model = FlowActionUpdateQuery.from_dict(body)
                assert model is not None
                back = model.to_dict()
                assert _differences(body, back) == [], (flow.id, action["id"])
                checked += 1
    for flow in plan.fixed_snapshot.flows:
        body = KlaviyoClient.create_payload(flow.name, flow.definition)
        created = FlowCreateQuery.from_dict(body)
        assert created is not None
        assert _differences(body, created.to_dict()) == [], flow.id
    assert checked >= 40

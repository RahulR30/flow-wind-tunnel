"""HTTP behaviour of the Klaviyo client, against mocked responses (no network)."""

from __future__ import annotations

import json

import httpx
import pytest
import respx

from windtunnel.klaviyo import API_REVISION, BASE_URL, KlaviyoClient, KlaviyoError, RateLimiter


@pytest.fixture
def client() -> KlaviyoClient:
    slept: list[float] = []
    c = KlaviyoClient("pk_test_123", sleep=slept.append)
    c.slept = slept  # type: ignore[attr-defined]
    return c


def test_requires_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("KLAVIYO_API_KEY", raising=False)
    with pytest.raises(KlaviyoError, match="KLAVIYO_API_KEY"):
        KlaviyoClient()


@respx.mock
def test_headers_and_pagination(client: KlaviyoClient) -> None:
    page2 = f"{BASE_URL}/api/metrics?page[cursor]=abc"
    route = respx.get(f"{BASE_URL}/api/metrics").mock(
        side_effect=[
            httpx.Response(
                200,
                json={
                    "data": [{"id": "M1", "attributes": {"name": "Placed Order"}}],
                    "links": {"next": page2},
                },
            ),
            httpx.Response(
                200,
                json={
                    "data": [{"id": "M2", "attributes": {"name": "Viewed Product"}}],
                    "links": {"next": None},
                },
            ),
        ]
    )
    metrics = client.metrics()
    assert [m.id for m in metrics] == ["M1", "M2"]
    req = route.calls[0].request
    assert req.headers["revision"] == API_REVISION
    assert req.headers["Authorization"] == "Klaviyo-API-Key pk_test_123"


@respx.mock
def test_retries_429_with_retry_after(client: KlaviyoClient) -> None:
    respx.get(f"{BASE_URL}/api/lists").mock(
        side_effect=[
            httpx.Response(429, headers={"Retry-After": "7"}),
            httpx.Response(200, json={"data": [], "links": {}}),
        ]
    )
    assert client.lists() == []
    assert 7.0 in client.slept  # type: ignore[attr-defined]


@respx.mock
def test_client_errors_surface_detail(client: KlaviyoClient) -> None:
    respx.get(f"{BASE_URL}/api/flows/F1").mock(
        return_value=httpx.Response(403, json={"errors": [{"detail": "missing scope flows:read"}]})
    )
    with pytest.raises(KlaviyoError, match="missing scope flows:read"):
        client.flow("F1")


@respx.mock
def test_get_flow_requests_definition(client: KlaviyoClient) -> None:
    route = respx.get(f"{BASE_URL}/api/flows/F1").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": {
                    "id": "F1",
                    "attributes": {
                        "name": "Cart",
                        "status": "live",
                        "definition": {"triggers": [], "actions": [], "entry_action_id": None},
                    },
                }
            },
        )
    )
    flow = client.flow("F1")
    assert flow.name == "Cart" and flow.status == "live"
    assert route.calls[0].request.url.params["additional-fields[flow]"] == "definition"


@respx.mock
def test_patch_and_create_payloads(client: KlaviyoClient) -> None:
    patch = respx.patch(f"{BASE_URL}/api/flow-actions/42").mock(
        return_value=httpx.Response(200, json={"data": {}})
    )
    post = respx.post(f"{BASE_URL}/api/flows").mock(
        return_value=httpx.Response(201, json={"data": {"id": "NEW"}})
    )
    action = {
        "id": "42",
        "type": "send-email",
        "links": {"next": None},
        "data": {"status": "live", "message": {"id": "msg1"}},
    }
    client.update_flow_action("42", action)
    body = json.loads(patch.calls[0].request.content)
    assert body == {
        "data": {"type": "flow-action", "id": "42", "attributes": {"definition": action}}
    }
    client.create_flow("Copy", {"triggers": [], "actions": [action], "entry_action_id": "42"})
    created = json.loads(post.calls[0].request.content)["data"]["attributes"]
    assert created["name"] == "Copy"
    assert created["definition"]["entry_action_id"] == "wt-42"
    assert "id" not in created["definition"]["actions"][0]["data"]["message"]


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

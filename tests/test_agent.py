"""The agent-facing service and the MCP server built on it."""

from __future__ import annotations

import json
from typing import Any

import pytest

from windtunnel.agent import ChangeRejected, WindTunnel
from windtunnel.fixes import ActionChange


@pytest.fixture(scope="module")
def tunnel() -> WindTunnel:
    from windtunnel.cli import DEMO_SNAPSHOT
    from windtunnel.snapshot import load_snapshot

    return WindTunnel.for_snapshot(
        load_snapshot(DEMO_SNAPSHOT), "2027-01-04", profiles=250, days=21
    )


def smart_sending_off(tunnel: WindTunnel) -> ActionChange:
    action = tunnel.get_action("FlChkt04", "4002")
    action["data"]["message"]["smart_sending_enabled"] = False
    return ActionChange("FlChkt04", "4002", action)


def test_list_flows_exposes_ids_and_message_settings(tunnel: WindTunnel) -> None:
    flows = {f["id"]: f for f in tunnel.list_flows()}
    assert flows["FlChkt04"]["trigger"] == "metric: Started Checkout"
    cart_email = next(a for a in flows["FlCart03"]["actions"] if a["id"] == "3002")
    assert cart_email["transactional"] is True


def test_get_action_returns_a_copy(tunnel: WindTunnel) -> None:
    a = tunnel.get_action("FlChkt04", "4002")
    a["data"]["message"]["smart_sending_enabled"] = False
    assert tunnel.get_action("FlChkt04", "4002")["data"]["message"]["smart_sending_enabled"]


def test_naive_change_is_flagged_as_a_regression(tunnel: WindTunnel) -> None:
    """Turning Smart Sending off on one checkout email fixes suppression but, because that flow
    has no purchase exit, sends more reminders after people have bought."""
    r = tunnel.simulate_change([smart_sending_off(tunnel)])
    m = r["metrics"]
    assert m["high_intent_messages_suppressed"]["verdict"] == "better on every seed"
    assert m["post_conversion_sends"]["verdict"] == "worse on every seed"
    assert "verdict" not in m["marketing_messages"]
    assert len(m["post_conversion_sends"]["change_per_seed"]) == 3
    assert r["exact"] is True and r["structural_warnings"] == []
    assert {f["rule"] for f in r["findings_introduced"]} == {"WT003"}
    (request,) = r["klaviyo_requests"]
    assert request["path"] == "/api/flow-actions/4002"
    assert (
        request["body"]["data"]["attributes"]["definition"]["data"]["message"][
            "smart_sending_enabled"
        ]
        is False
    )


def test_baseline_is_untouched_by_simulation(tunnel: WindTunnel) -> None:
    tunnel.simulate_change([smart_sending_off(tunnel)])
    assert tunnel.get_action("FlChkt04", "4002")["data"]["message"]["smart_sending_enabled"] is True


def test_proposed_fixes_improve_every_seed(tunnel: WindTunnel) -> None:
    p = tunnel.propose_fixes()
    assert all(f["rule"] in {"WT002", "WT004", "WT005", "WT102"} for f in p["fixes"])
    m = p["evaluation"]["metrics"]
    for key in (
        "high_intent_messages_suppressed",
        "post_conversion_sends",
        "pct_profiles_over_pressure_threshold",
    ):
        assert m[key]["verdict"] == "better on every seed", key
    # One change per action, carrying every fix made to it.
    keys = [(c["flow_id"], c["action_id"]) for c in p["changes"]]
    assert len(keys) == len(set(keys))


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda a: a.update(id="9999"), "does not match"),
        (lambda a: a["links"].update(next="4002"), "cycle"),
        (lambda a: a["links"].update(next="nope"), "unknown action"),
    ],
)
def test_bad_changes_are_rejected(tunnel: WindTunnel, mutate: Any, message: str) -> None:
    action = tunnel.get_action("FlChkt04", "4002")
    mutate(action)
    with pytest.raises(ChangeRejected, match=message):
        tunnel.simulate_change([ActionChange("FlChkt04", "4002", action)])


def test_unknown_ids_and_empty_changes(tunnel: WindTunnel) -> None:
    with pytest.raises(ChangeRejected, match="Unknown flow"):
        tunnel.get_action("nope", "1")
    with pytest.raises(ChangeRejected, match="Unknown action"):
        tunnel.simulate_change([ActionChange("FlChkt04", "nope", {})])
    with pytest.raises(ChangeRejected):
        tunnel.simulate_change([])
    with pytest.raises(ChangeRejected, match="Unknown profile"):
        tunnel.trace("nobody")


def test_skipping_a_step_warns_about_unreachable_actions(tunnel: WindTunnel) -> None:
    action = tunnel.get_action("FlChkt04", "4002")
    action["links"]["next"] = None  # drop everything after Checkout #1
    r = tunnel.simulate_change([ActionChange("FlChkt04", "4002", action)])
    assert r["structural_warnings"] and "unreachable" in r["structural_warnings"][0]


class TestMcpServer:
    mcp = pytest.importorskip("mcp")

    def call(self, tunnel: WindTunnel, tool: str, args: dict[str, Any] | None = None) -> Any:
        import anyio
        from mcp import Client

        from windtunnel.mcp_server import build_server

        async def go() -> Any:
            async with Client(build_server(tunnel)) as client:
                if tool == "__list__":
                    return (await client.list_tools()).tools
                return await client.call_tool(tool, args or {})

        return anyio.run(go)

    def test_tools_are_read_only(self, tunnel: WindTunnel) -> None:
        tools = {t.name: t for t in self.call(tunnel, "__list__")}
        assert set(tools) == {
            "list_flows",
            "get_action",
            "lint_account",
            "simulate_change",
            "propose_fixes",
            "trace_profile",
        }
        for t in tools.values():
            assert t.annotations is not None and t.annotations.read_only_hint is True
            assert t.annotations.destructive_hint is False
        schema = tools["simulate_change"].input_schema
        assert "changes" in schema["properties"]

    def test_simulate_change_over_mcp(self, tunnel: WindTunnel) -> None:
        change = smart_sending_off(tunnel)
        result = self.call(
            tunnel,
            "simulate_change",
            {
                "changes": [
                    {
                        "flow_id": change.flow_id,
                        "action_id": change.action_id,
                        "definition": dict(change.definition),
                    }
                ]
            },
        )
        assert not result.is_error
        payload = result.structured_content or json.loads(result.content[0].text)
        payload = payload.get("result", payload)
        assert payload["metrics"]["post_conversion_sends"]["verdict"] == "worse on every seed"

    def test_errors_are_tool_errors(self, tunnel: WindTunnel) -> None:
        result = self.call(tunnel, "get_action", {"flow_id": "nope", "action_id": "1"})
        assert result.is_error
        assert "Unknown flow" in result.content[0].text


def test_mcp_over_stdio_subprocess() -> None:
    """The real transport: nothing but protocol may reach stdout."""
    pytest.importorskip("mcp")
    import sys

    import anyio
    from mcp import Client, StdioServerParameters

    async def go() -> tuple[list[str], bool]:
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "windtunnel.cli", "mcp", "--profiles", "40", "--days", "7", "--seeds", "1"],
        )
        async with Client(params) as client:
            names = [t.name for t in (await client.list_tools()).tools]
            result = await client.call_tool("lint_account", {})
            return names, bool(result.is_error)

    names, is_error = anyio.run(go)
    assert "simulate_change" in names
    assert not is_error

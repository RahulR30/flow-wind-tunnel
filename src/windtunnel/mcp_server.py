"""MCP server: lets an AI agent test a Klaviyo flow change before making it.

Klaviyo's MCP server lets an agent read and edit flows. This server is its companion: it never
talks to Klaviyo and never writes anything. Every tool is read-only and works on the account
snapshot chosen when the server starts (the model cannot pass file paths).

Requires the optional ``mcp`` extra (MCP Python SDK 2.x)::

    uv sync --extra mcp
    windtunnel mcp path/to/snapshot.json
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from pydantic import BaseModel, Field

from windtunnel.agent import ChangeRejected, WindTunnel
from windtunnel.fixes import ActionChange

INSTRUCTIONS = """\
Flow Wind Tunnel simulates a Klaviyo account's flows against synthetic customers.
Before changing a flow action in Klaviyo, call simulate_change with the full new action
definition and check the result: metrics marked 'worse on every seed', findings_introduced,
and structural_warnings. Results are simulations of synthetic customers, not predictions of
revenue; 'exact: false' means some Klaviyo features were not modeled (see unknown_features).
"""


class ActionChangeIn(BaseModel):
    flow_id: str = Field(description="Flow id, from list_flows.")
    action_id: str = Field(description="Id of the action to replace, from list_flows.")
    definition: dict[str, Any] = Field(
        description="The complete new action definition, as get_action returns it "
        "(the body of Klaviyo's PATCH /api/flow-actions/{id})."
    )


def build_server(tunnel: WindTunnel) -> Any:
    """Create the MCP server. Imported lazily so the core package does not need ``mcp``."""
    try:
        from mcp.server.mcpserver import MCPServer
        from mcp.server.mcpserver.exceptions import ToolError
        from mcp.types import ToolAnnotations
    except ImportError as exc:  # pragma: no cover - depends on the environment
        raise RuntimeError(
            "The MCP server needs the optional dependency: uv sync --extra mcp (mcp>=2.4)"
        ) from exc

    from windtunnel import __version__

    server = MCPServer(
        name="flow-wind-tunnel",
        title="Flow Wind Tunnel",
        version=__version__,
        instructions=INSTRUCTIONS,
    )

    @contextmanager
    def rejections_as_tool_errors() -> Iterator[None]:
        # The SDK hides the text of unexpected exceptions; ToolError text reaches the agent,
        # which needs it to correct its request.
        try:
            yield
        except ChangeRejected as exc:
            raise ToolError(str(exc)) from exc

    read_only = ToolAnnotations(
        read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False
    )

    @server.tool(annotations=read_only)
    def list_flows() -> list[dict[str, Any]]:
        """List the account's flows with their triggers and every action's id, type and status."""
        with rejections_as_tool_errors():
            return tunnel.list_flows()

    @server.tool(annotations=read_only)
    def get_action(flow_id: str, action_id: str) -> dict[str, Any]:
        """Return one action's full definition, ready to edit and pass to simulate_change."""
        with rejections_as_tool_errors():
            return tunnel.get_action(flow_id, action_id)

    @server.tool(annotations=read_only)
    def lint_account() -> dict[str, Any]:
        """Simulate the account as it is and list every finding (collisions, suppressed
        high-intent messages, sends after purchase, risky settings), worst first."""
        with rejections_as_tool_errors():
            return tunnel.lint()

    @server.tool(annotations=read_only)
    def simulate_change(changes: list[ActionChangeIn]) -> dict[str, Any]:
        """Replay the same synthetic customers with the given action definitions replaced and
        report the paired before/after difference, findings resolved and introduced, and the
        exact Klaviyo API request that would make the change. Writes nothing."""
        with rejections_as_tool_errors():
            return tunnel.simulate_change(
                [ActionChange(c.flow_id, c.action_id, c.definition) for c in changes]
            )

    @server.tool(annotations=read_only)
    def propose_fixes() -> dict[str, Any]:
        """Plan fixes for the auto-fixable findings, iterating until no new ones appear, and
        evaluate them with simulate_change. Returns the changes; applies nothing."""
        with rejections_as_tool_errors():
            return tunnel.propose_fixes()

    @server.tool(annotations=read_only)
    def trace_profile(profile_id: str = "maya") -> list[dict[str, Any]]:
        """Step-by-step log of what every flow did to one synthetic profile ('maya' is the
        scripted example; others are 'syn-00000', 'syn-00001', ...)."""
        with rejections_as_tool_errors():
            return tunnel.trace(profile_id)

    return server

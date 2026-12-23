"""Why an agent should simulate before editing: one plausible single change, evaluated.

Run: uv run python examples/naive_change.py
"""

from windtunnel.agent import WindTunnel
from windtunnel.cli import DEMO_SNAPSHOT
from windtunnel.fixes import ActionChange
from windtunnel.snapshot import load_snapshot

tunnel = WindTunnel.for_snapshot(load_snapshot(DEMO_SNAPSHOT), "2027-01-04")
action = tunnel.get_action("FlChkt04", "4002")  # Checkout #1
action["data"]["message"]["smart_sending_enabled"] = False
result = tunnel.simulate_change([ActionChange("FlChkt04", "4002", action)])
for name, m in result["metrics"].items():
    print(f"{name:40} {m['before_mean']:>8} -> {m['after_mean']:>8}  {m.get('verdict', '')}")

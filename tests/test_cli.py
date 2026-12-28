from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from windtunnel.cli import DEMO_SNAPSHOT, app

runner = CliRunner()


def test_demo_writes_report(tmp_path: Path) -> None:
    out = tmp_path / "r.html"
    result = runner.invoke(
        app, ["demo", "--out", str(out), "--profiles", "150", "--seeds", "1,2", "--days", "14"]
    )
    assert result.exit_code == 0, result.output
    html = out.read_text()
    assert "Flow Wind Tunnel report" in html and "Maya, after fixes" in html
    assert "http://" not in html and "https://" not in html  # fully offline


def test_audit_exit_code_and_json(tmp_path: Path) -> None:
    js = tmp_path / "out.json"
    failing = runner.invoke(
        app, ["audit", str(DEMO_SNAPSHOT), "--profiles", "150", "--days", "14", "--json", str(js)]
    )
    assert failing.exit_code == 1
    data = json.loads(js.read_text())
    assert data["exact"] is True and any(f["rule"] == "WT002" for f in data["findings"])
    passing = runner.invoke(
        app, ["audit", str(DEMO_SNAPSHOT), "--profiles", "50", "--days", "7", "--fail-on", "never"]
    )
    assert passing.exit_code == 0


def test_fix_then_apply_dry_run(tmp_path: Path) -> None:
    fixed = tmp_path / "fixed.json"
    r = runner.invoke(
        app,
        [
            "fix",
            str(DEMO_SNAPSHOT),
            "--out",
            str(fixed),
            "--report",
            str(tmp_path / "r.html"),
            "--profiles",
            "150",
            "--seeds",
            "1",
            "--days",
            "14",
        ],
    )
    assert r.exit_code == 0, r.output
    dry = runner.invoke(
        app,
        ["apply", str(DEMO_SNAPSHOT), str(fixed), "--mode", "patch"],
        env={"KLAVIYO_API_KEY": "unused"},
    )
    assert dry.exit_code == 0, dry.output
    assert "dry run" in dry.output and "PATCH /api/flow-actions/3002" in dry.output
    copies = runner.invoke(
        app,
        ["apply", str(DEMO_SNAPSHOT), str(fixed), "--mode", "draft"],
        env={"KLAVIYO_API_KEY": "unused", "COLUMNS": "200"},
    )
    assert copies.exit_code == 0, copies.output
    lines = [ln for ln in copies.output.splitlines() if "would call POST /api/flows" in ln]
    assert lines and len(lines) == len(set(lines))  # one copy per flow, not per action


def test_trace_command() -> None:
    r = runner.invoke(
        app,
        ["trace", str(DEMO_SNAPSHOT), "--profile", "maya", "--profiles", "20"],
        env={"COLUMNS": "200"},
    )
    assert r.exit_code == 0, r.output
    assert "Checkout #1 - Complete your order: Smart Sending" in r.output


def test_account_without_ecommerce_metrics_fails_cleanly(tmp_path: Path) -> None:
    from windtunnel.snapshot import AccountSnapshot, save_snapshot

    empty = tmp_path / "empty.json"
    save_snapshot(AccountSnapshot(account_name="empty", timezone="UTC"), empty)
    r = runner.invoke(app, ["audit", str(empty), "--profiles", "5", "--days", "2"])
    assert r.exit_code == 2
    assert "Cannot build synthetic customers" in r.output
    assert "Traceback" not in r.output


@pytest.mark.parametrize("content", ["not json", "[]", '{"flows": [{"id": "F"}]}'])
def test_unreadable_snapshot_gives_a_message_not_a_traceback(tmp_path: Path, content: str) -> None:
    path = tmp_path / "bad.json"
    path.write_text(content, encoding="utf-8")
    result = runner.invoke(app, ["audit", str(path)])
    assert result.exit_code == 2
    assert "Cannot read" in result.output

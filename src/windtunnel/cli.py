"""Command-line interface: `windtunnel --help`."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Annotated
from zoneinfo import ZoneInfo

import typer
from rich.console import Console
from rich.table import Table

from windtunnel.analysis import Policy
from windtunnel.checks import definition_problem
from windtunnel.engine import Scenario, SimConfig
from windtunnel.plan import AUTO_FIX_RULES, audit, build_scenarios, compare
from windtunnel.report import render_report
from windtunnel.rules import finding_to_dict
from windtunnel.snapshot import AccountSnapshot, load_snapshot, save_snapshot

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="See every message every customer will get from your Klaviyo flows, before it ships.",
)
console = Console()
err_console = Console(stderr=True)
DEMO_SNAPSHOT = Path(__file__).parent / "data" / "demo_account.json"
DEFAULT_START = "2027-01-04"

SnapshotArg = Annotated[
    Path,
    typer.Argument(
        exists=True, dir_okay=False, help="Account snapshot JSON (from `windtunnel pull`)."
    ),
]
StartOpt = Annotated[
    str, typer.Option(help="Simulation start date (YYYY-MM-DD) in the account timezone.")
]
DaysOpt = Annotated[int, typer.Option(min=1, max=120, help="Days to simulate.")]
ProfilesOpt = Annotated[int, typer.Option(min=1, max=100_000, help="Synthetic profiles per seed.")]
SeedsOpt = Annotated[
    str, typer.Option(help="Comma-separated seeds; more seeds give a variance estimate.")
]


def _load(path: Path) -> AccountSnapshot:
    try:
        return load_snapshot(path)
    except ValueError as exc:  # not JSON, or not shaped like a snapshot
        err_console.print(f"[red]Cannot read {path} as a snapshot:[/red]", str(exc)[:300])
        err_console.print("Create one with `windtunnel pull`.")
        raise typer.Exit(2) from exc


def _start(snapshot: AccountSnapshot, start: str) -> int:
    day = datetime.fromisoformat(start).replace(tzinfo=ZoneInfo(snapshot.timezone))
    return int(day.timestamp())


def _scenarios(
    snapshot: AccountSnapshot, start: int, days: int, size: int, seeds: list[int]
) -> list[Scenario]:
    try:
        return build_scenarios(snapshot, start, days, size, seeds)
    except ValueError as exc:  # e.g. the account lacks the metrics the personas need
        err_console.print(f"[red]Cannot build synthetic customers:[/red] {exc}")
        err_console.print("See docs/VERIFY.md, step 0, for the metrics an account needs.")
        raise typer.Exit(2) from exc


_STATUS_HINTS = {
    401: "The API key was rejected. Check KLAVIYO_API_KEY is a private key (pk_...).",
    403: "The key lacks a scope. Reads need flows:read, segments:read, lists:read and "
    "metrics:read; apply also needs flows:write; track needs events:write.",
    429: "Klaviyo kept rate-limiting after several retries. Wait a minute and run it again.",
}


@contextmanager
def _klaviyo_errors(done: list[str] | None = None) -> Iterator[None]:
    """Turn Klaviyo failures into a short message and exit code 1 instead of a traceback."""
    from windtunnel.klaviyo import KlaviyoError

    try:
        yield
    except KlaviyoError as exc:
        err_console.print(f"[red]{exc}[/red]")
        if hint := _STATUS_HINTS.get(exc.status):
            err_console.print(hint)
        if done:
            err_console.print(f"Already written before the failure: {', '.join(done)}")
        raise typer.Exit(1) from exc


def _seeds(text: str) -> list[int]:
    try:
        return [int(s) for s in text.split(",") if s.strip()]
    except ValueError as exc:
        raise typer.BadParameter("Seeds must be integers, e.g. 1,2,3") from exc


def _print_metrics(title: str, rows: dict[str, str]) -> None:
    table = Table(title=title, show_header=False, title_justify="left")
    for k, v in rows.items():
        table.add_row(k.replace("_", " "), v)
    console.print(table)


@app.command()
def demo(
    out: Annotated[Path, typer.Option(help="Where to write the HTML report.")] = Path(
        "windtunnel-report.html"
    ),
    profiles: ProfilesOpt = 2000,
    seeds: SeedsOpt = "1,2,3",
    days: DaysOpt = 30,
) -> None:
    """Run the full pipeline on the bundled synthetic account. No API key needed."""
    _run_compare(DEMO_SNAPSHOT, out, profiles, _seeds(seeds), days, DEFAULT_START, None)


@app.command("audit")
def audit_cmd(
    snapshot: SnapshotArg,
    report: Annotated[Path | None, typer.Option(help="Write an HTML report here.")] = None,
    json_out: Annotated[
        Path | None, typer.Option("--json", help="Write findings and metrics as JSON.")
    ] = None,
    profiles: ProfilesOpt = 2000,
    seed: Annotated[int, typer.Option(help="Population seed.")] = 1,
    days: DaysOpt = 30,
    start: StartOpt = DEFAULT_START,
    fail_on: Annotated[
        str,
        typer.Option(
            help="Exit 1 if any finding is at least this severe: error|warning|info|never."
        ),
    ] = "error",
) -> None:
    """Simulate an account and lint its flows. CI-friendly exit code."""
    snap = _load(snapshot)
    config = SimConfig(start=_start(snap, start), days=days)
    scenario = _scenarios(snap, config.start, days, profiles, [seed])[0]
    result = audit(snap, scenario, config, Policy())
    _print_metrics("Simulation", {k: str(v) for k, v in result.metrics.summary().items()})
    table = Table("Severity", "Rule", "Finding", title="Findings", title_justify="left")
    for f in result.findings:
        table.add_row(f.severity, f.rule, f.title)
    console.print(table)
    if report:
        report.write_text(
            render_report(result, scenario_note=scenario.description, seeds=[seed]),
            encoding="utf-8",
        )
        console.print(f"Report: {report}")
    if json_out:
        json_out.write_text(
            json.dumps(
                {
                    "metrics": result.metrics.summary(),
                    "exact": result.result.is_exact,
                    "findings": [finding_to_dict(f) for f in result.findings],
                },
                indent=2,
            ),
            encoding="utf-8",
        )
    levels = {"error": 0, "warning": 1, "info": 2}
    if fail_on != "never":
        threshold = levels.get(fail_on)
        if threshold is None:
            raise typer.BadParameter("--fail-on must be error, warning, info or never")
        if any(levels[f.severity] <= threshold for f in result.findings):
            raise typer.Exit(code=1)


@app.command()
def fix(
    snapshot: SnapshotArg,
    out: Annotated[Path, typer.Option(help="Write the fixed snapshot here.")] = Path(
        "fixed-snapshot.json"
    ),
    report: Annotated[Path, typer.Option(help="Write a before/after HTML report here.")] = Path(
        "windtunnel-report.html"
    ),
    profiles: ProfilesOpt = 2000,
    seeds: SeedsOpt = "1,2,3",
    days: DaysOpt = 30,
    start: StartOpt = DEFAULT_START,
    rules: Annotated[str, typer.Option(help="Comma-separated rules to auto-fix.")] = ",".join(
        AUTO_FIX_RULES
    ),
) -> None:
    """Plan fixes offline, re-simulate, write a before/after report. Never writes to Klaviyo."""
    _run_compare(
        snapshot,
        report,
        profiles,
        _seeds(seeds),
        days,
        start,
        out,
        tuple(r.strip() for r in rules.split(",")),
    )


def _run_compare(
    snapshot_path: Path,
    report: Path,
    profiles: int,
    seeds: list[int],
    days: int,
    start: str,
    fixed_out: Path | None,
    rules: tuple[str, ...] = AUTO_FIX_RULES,
) -> None:
    snap = _load(snapshot_path)
    config = SimConfig(start=_start(snap, start), days=days)
    policy = Policy()
    with console.status(
        f"Simulating {profiles:,} synthetic profiles x {len(seeds)} seeds x {days} days..."
    ):
        scenarios = _scenarios(snap, config.start, days, profiles, seeds)
        comparison = compare(snap, scenarios, config, policy, rules)
    table = Table(
        "Metric",
        "Before",
        "After",
        title=f"{snap.account_name}: before -> after ({len(seeds)} seeds)",
        title_justify="left",
    )
    for key in comparison.before:
        table.add_row(
            key.replace("_", " "), comparison.before[key].fmt(), comparison.after[key].fmt()
        )
    console.print(table)
    console.print(
        f"{len(comparison.plan.applied)} fixes over {len(comparison.plan.rounds)} round(s)."
    )
    report.write_text(
        render_report(
            comparison.before_audits[0],
            comparison=comparison,
            policy=policy,
            scenario_note=scenarios[0].description,
            seeds=seeds,
        ),
        encoding="utf-8",
    )
    console.print(f"Report: [bold]{report}[/bold]")
    if fixed_out:
        save_snapshot(comparison.plan.fixed_snapshot, fixed_out)
        console.print(f"Fixed snapshot: {fixed_out}")


@app.command()
def trace(
    snapshot: SnapshotArg,
    profile: Annotated[str, typer.Option(help="Profile id to trace (e.g. maya).")] = "maya",
    profiles: ProfilesOpt = 200,
    seed: Annotated[int, typer.Option()] = 1,
    days: DaysOpt = 7,
    start: StartOpt = DEFAULT_START,
) -> None:
    """Explain, step by step, what every flow did to one profile."""
    snap = _load(snapshot)
    config = SimConfig(start=_start(snap, start), days=days)
    scenario = _scenarios(snap, config.start, days, profiles, [seed])[0]
    result = audit(snap, scenario, config, Policy()).result
    if profile not in result.profiles:
        raise typer.BadParameter(f"No profile {profile!r}; try one of: maya, syn-00000")
    tz = ZoneInfo(result.profiles[profile].timezone)
    table = Table(
        "When", "What", "Flow", "Detail", title=f"Trace for {profile}", title_justify="left"
    )
    for t in result.trace_for(profile):
        table.add_row(
            datetime.fromtimestamp(t.time, tz).strftime("%a %b %d %H:%M"),
            t.kind,
            result.flows[t.flow_id].name if t.flow_id else "",
            t.detail,
        )
    console.print(table)


@app.command()
def pull(
    out: Annotated[Path, typer.Option(help="Snapshot file to write.")] = Path("snapshot.json"),
    account_name: Annotated[str, typer.Option(help="Label for reports.")] = "My Klaviyo account",
    timezone: Annotated[str, typer.Option(help="Account timezone (IANA).")] = "America/New_York",
) -> None:
    """Read flows, segments, lists and metrics from Klaviyo (needs KLAVIYO_API_KEY). Read-only."""
    from windtunnel.klaviyo import KlaviyoClient

    with (
        _klaviyo_errors(),
        KlaviyoClient() as client,
        console.status("Reading account...") as status,
    ):
        snap = client.pull_snapshot(
            account_name, timezone, on_progress=lambda m: status.update(f"Reading {m}...")
        )
    save_snapshot(snap, out)
    console.print(f"Saved {len(snap.flows)} flows, {len(snap.segments)} segments to {out}")


def _key_values(items: list[str] | None, option: str) -> dict[str, object]:
    """Parse key=value pairs; values are JSON when they parse as JSON, otherwise strings."""
    out: dict[str, object] = {}
    for item in items or []:
        key, sep, raw = item.partition("=")
        if not sep or not key:
            raise typer.BadParameter(f"{option} must be key=value, got {item!r}")
        try:
            out[key] = json.loads(raw)
        except ValueError:
            out[key] = raw
    return out


@app.command()
def track(
    email: Annotated[str, typer.Option(help="Profile email. Use only your own addresses.")],
    metric: Annotated[str, typer.Option(help="Metric name, e.g. 'Started Checkout'.")],
    prop: Annotated[
        list[str] | None,
        typer.Option(
            help="Event property as key=value (repeatable). Values are parsed as JSON "
            "when possible, so $value=249 is a number."
        ),
    ] = None,
    profile_prop: Annotated[
        list[str] | None,
        typer.Option(help="Profile property to set with the event, as key=value (repeatable)."),
    ] = None,
    backfill: Annotated[
        bool,
        typer.Option(help="Record the event without triggering any flow (creates the metric)."),
    ] = False,
) -> None:
    """Send one test event to Klaviyo (needs events:write). For docs/VERIFY.md only."""
    from windtunnel.klaviyo import KlaviyoClient

    with _klaviyo_errors(), KlaviyoClient() as client:
        client.create_event(
            email,
            metric,
            _key_values(prop, "--prop"),
            backfill=backfill,
            profile_properties=_key_values(profile_prop, "--profile-prop"),
        )
    note = " (backfill: no flows triggered)" if backfill else ""
    console.print(f"Sent {metric!r} for {email}{note}")


@app.command()
def apply(
    original: SnapshotArg,
    fixed: Annotated[
        Path,
        typer.Argument(exists=True, dir_okay=False, help="Fixed snapshot from `windtunnel fix`."),
    ],
    mode: Annotated[
        str,
        typer.Option(
            help="draft: create a copy of each changed flow with every action set to draft, "
            "so nothing sends. patch: edit the live flow's actions in place."
        ),
    ] = "draft",
    yes: Annotated[
        bool,
        typer.Option("--yes", help="Actually write to Klaviyo. Without it, this is a dry run."),
    ] = False,
) -> None:
    """Write fixes back to Klaviyo. Dry run unless --yes."""
    from windtunnel.klaviyo import KlaviyoClient

    before, after = _load(original), _load(fixed)
    changed: list[tuple[str, str, dict[str, object]]] = []
    old_flows = {f.id: f for f in before.flows}
    for flow in after.flows:
        old = old_flows.get(flow.id)
        if old is None or old.definition == flow.definition:
            continue
        if problem := definition_problem(old.definition) or definition_problem(flow.definition):
            err_console.print(
                f"[red]Not writing anything: {flow.name} is unreadable:[/red]", problem
            )
            raise typer.Exit(2)
        old_actions = {str(a.get("id")): a for a in old.definition.get("actions", [])}
        for action in flow.definition.get("actions", []):
            if old_actions.get(str(action.get("id"))) != action:
                changed.append((flow.id, str(action.get("id")), action))
    if not changed:
        console.print("No differences between the snapshots.")
        return
    flows_touched = sorted({fid for fid, _, _ in changed})
    console.print(
        f"{len(changed)} changed actions in {len(flows_touched)} flows; mode={mode}; "
        f"{'WRITING' if yes else 'dry run'}"
    )
    if mode not in ("draft", "patch"):
        raise typer.BadParameter("--mode must be draft or patch")
    if not yes:
        if mode == "patch":
            for _fid, aid, _ in changed:
                console.print(f"  would call PATCH /api/flow-actions/{aid}")
        else:
            for fid in flows_touched:
                console.print(f"  would call POST /api/flows (copy of {fid}, every action draft)")
        return
    done: list[str] = []
    with _klaviyo_errors(done), KlaviyoClient() as client:
        if mode == "patch":
            for _fid, aid, action in changed:
                client.update_flow_action(aid, action)
                done.append(f"action {aid}")
                console.print(f"  patched action {aid}")
        else:
            by_id = {f.id: f for f in after.flows}
            for fid in flows_touched:
                created = client.create_flow(
                    f"{by_id[fid].name} [Wind Tunnel fix]", by_id[fid].definition
                )
                new_id = created.get("data", {}).get("id")
                done.append(f"flow {new_id} (copy of {fid})")
                console.print(f"  created flow {new_id} from {fid} (actions in draft)")


@app.command("mcp")
def mcp_command(
    snapshot: Annotated[
        Path | None,
        typer.Argument(exists=True, dir_okay=False, help="Snapshot JSON; default: the demo."),
    ] = None,
    profiles: ProfilesOpt = 500,
    seeds: SeedsOpt = "1,2,3",
    days: DaysOpt = 30,
    start: StartOpt = DEFAULT_START,
) -> None:
    """Serve the simulator to AI agents over MCP (stdio). Read-only; never calls Klaviyo."""
    from windtunnel.agent import WindTunnel
    from windtunnel.mcp_server import build_server

    snap = _load(snapshot or DEMO_SNAPSHOT)
    tunnel = WindTunnel.for_snapshot(snap, start, days=days, profiles=profiles, seeds=_seeds(seeds))
    # Fail now, with a readable message, rather than inside the first tool call.
    _scenarios(snap, tunnel.start, days, 1, [1])
    # stdout carries the MCP protocol: nothing else may be printed there.
    build_server(tunnel).run("stdio")


if __name__ == "__main__":  # pragma: no cover
    app()

# Flow Wind Tunnel

**See every message every customer will get from your Klaviyo flows, before it ships.**

Flow Wind Tunnel pulls a Klaviyo account's flows through the API and replays thousands of
synthetic shoppers through *all of them at once*. It shows which messages each person
receives, which ones Klaviyo skips and why, and where flows collide. It then plans
fixes, proves on the same shoppers that they help, and writes them back to Klaviyo. AI agents
can use it through an MCP server to test a flow edit before making it.

It is deterministic: the same account and seed always give the same answer, and every
decision can be traced step by step.

![Report overview: headline metrics and one customer's inbox before and after the fixes](docs/img/report-overview.png)

---

## The problem

A Klaviyo store typically runs several automated flows at once: welcome, browse abandonment,
cart abandonment, checkout abandonment, post-purchase, VIP, birthday. Each flow is built and
previewed **on its own**. Customers experience them **together**.

Take Maya, a customer in the bundled demo account. On one ordinary morning she:

1. joins the newsletter at 9:05, and gets Welcome #1;
2. views a parka at 9:12; Browse Abandonment is due at 10:12 but Smart Sending skips it;
3. adds the parka to her cart at 10:40, then starts checkout at 11:30;
4. at 13:30, **"Checkout #1 – Complete your order" is skipped by Smart Sending**, because
   Welcome #1 went out within the last 16 hours.

The most valuable message of her day never arrives. Klaviyo does record the skip, in that
email's own *Skipped* list, but only after it has happened, and you have to go and look for it.
A flow's preview cannot show it, because the cause is in a *different* flow. Merchants ask about this
in Klaviyo's own community ([example thread](https://community.klaviyo.com/marketing-30/how-to-know-if-multiple-klaviyo-flows-will-fire-on-the-same-person-and-what-to-do-about-it-19330)).

The demo account (a fictional outdoor brand, Juniper Outdoor Co.) has the kinds of mistakes
that are easy to make. Across 2,001 synthetic shoppers per seed, 30 days, 3 seeds:

| | Before | After the fix plan |
|---|---|---|
| High-intent messages (cart/checkout) silently suppressed | 264 ± 14 | 0.7 ± 1.2 |
| Reminders sent after the customer had already bought | 393 ± 13 | 0 |
| Shoppers getting 3+ messages in 24 h | 7.9% ± 0.5 | 4.5% ± 0.4 |
| Marketing messages sent | 6,851 ± 66 | 6,902 ± 46 |

*(mean ± standard deviation across seeds; reproduce with `uv run windtunnel demo`.)*

These are **synthetic** shoppers in a **fictional** account. They show what the tool finds and
fixes; they are not a measurement of any real store.

## What it does

| | |
|---|---|
| **Simulate** | A discrete-event engine runs every live flow against the same population: triggers, filters, delays (timezone- and DST-aware), splits, Smart Sending, consent, transactional messages, profile updates, list updates, segments that change over time. See [docs/SEMANTICS.md](docs/SEMANTICS.md). |
| **Lint** | 11 rules: static checks on flow definitions and checks on the simulated behaviour (see [Rules](#rules)). |
| **Explain** | `windtunnel trace` prints every step for one profile: entered, waited, branched, sent, or skipped and why. |
| **Fix** | Proposes concrete edits (a message filter, a Smart Sending or transactional setting), re-simulates, and repeats until no new issues appear. Fixing one problem can expose another: in the demo, un-flagging a "transactional" cart email makes it subject to Smart Sending, which round 2 handles. |
| **Prove** | Before and after runs use *common random numbers*: the same shoppers and events, so a difference comes from the change, not from noise. Results are reported per seed. |
| **Write back** | `windtunnel apply` sends the fixes to Klaviyo, either as new copies of the flows with every action in draft (nothing can send), or as in-place edits. Without `--yes`, it is a dry run. |
| **For AI agents** | `windtunnel mcp` serves six read-only MCP tools, so an agent that edits flows (for example through Klaviyo's MCP server) can call `simulate_change` first. |

### Why agents need this

Here is one plausible change an agent might make to stop the checkout reminder being
suppressed: turn Smart Sending off on Checkout #1. `simulate_change` evaluates it on the same
shoppers ([examples/naive_change.py](examples/naive_change.py), 501 shoppers × 3 seeds):

```
pct_profiles_over_pressure_threshold     8.913 ->    16.57  worse on every seed
high_intent_messages_suppressed         66.333 ->      3.0  better on every seed
post_conversion_sends                   94.667 ->  170.333  worse on every seed
```

It fixes the symptom and makes two other things worse: the checkout flow has no "stop if
they bought" exit, so more reminders now reach people who already ordered. The full fix plan
(which adds that exit as well) improves all three on every seed. Composer and other AI
assistants can *describe* what a flow should do. This tool *computes* what the account will
actually do.

![Findings with evidence and example profiles](docs/img/report-findings.png)

## How it works

```
Klaviyo API (read-only)                 offline, deterministic                 Klaviyo API (opt-in)
┌──────────────────────┐   snapshot   ┌───────────────────────────────┐ plan ┌──────────────────────┐
│ GET flows+definition │ ───────────▶ │ parse → simulate → analyze    │ ───▶ │ PATCH flow-actions   │
│ GET segments, lists, │    (JSON)    │   ▲          │                │      │  or POST flows       │
│     metrics          │              │   │   rules + fix planner     │      │  (copies, all draft) │
└──────────────────────┘              │   └── re-simulate (fixpoint) ─┘      └──────────────────────┘
                                      │ report.html · JSON · MCP tools│
                                      └───────────────────────────────┘
```

- **Snapshot** (`snapshot.py`): flows are stored exactly as Klaviyo returns them, so a fix is
  an edit of Klaviyo's own JSON and writing back loses nothing. `pull` reads no customer
  profiles.
- **Engine** (`engine.py`): a priority-queue discrete-event simulation. Conditions use
  three-valued logic (`conditions.py`): a feature that isn't modelled evaluates to *unknown*,
  is reported, and the result is marked inexact rather than silently guessed. Running with
  `unknown_policy="pass"` and `"fail"` gives bounds.
- **Population** (`population.py`): seeded synthetic shoppers (window-shoppers, considerers,
  decisive buyers, loyal customers, unsubscribed) with realistic browse → cart → checkout →
  order funnels, active hours, timezones, consent and history. All names use `example.com` and
  `555-01xx` numbers.
- **Analysis and rules** (`analysis.py`, `rules.py`): pressure in rolling 24 h windows,
  pairwise flow overlap, suppressions with the message that caused them, sends after
  conversion, unexercised steps.
- **Planner** (`plan.py`, `fixes.py`): applies the auto-fixable findings, re-simulates, and
  stops when nothing new is proposed (at most 3 rounds).
- **Report** (`report.py`, one self-contained HTML file, works offline): headline tiles,
  per-customer inbox timelines (one row per flow, hollow marks for skipped messages), findings,
  fix plan, a pressure histogram and a flow-overlap heatmap, light and dark themes, a table view
  for every chart.

![Flow overlap heatmap](docs/img/report-heatmap.png)

## How it uses Klaviyo

All API calls go through Klaviyo's official Python SDK,
[`klaviyo-api`](https://github.com/klaviyo/klaviyo-api-python) (v25, API revision `2026-10-15`).

| Klaviyo surface | Used for |
|---|---|
| `Flows.get_flows` + `Flows.get_flow(..., additional_fields_flow=["definition"])` (`GET /api/flows`, `GET /api/flows/{id}`) | Read every flow's full definition (triggers, filters, actions, links). |
| `Segments.get_segments` (with `definition`), `Lists.get_lists`, `Metrics.get_metrics` | Segment logic for membership over time; names for reports. |
| `Flows.update_flow_action` (`PATCH /api/flow-actions/{id}`) | Apply a fix to a live flow (`--mode patch`). |
| `Flows.create_flow` (`POST /api/flows`) | Create a fixed copy, every action in draft (`--mode draft`, the default). |
| Flow definition schema (OpenAPI `2026-10-15`) | The simulator's input format. Tests validate the demo and every generated fix against the published spec. |
| MCP | A companion MCP server for agents working with Klaviyo's own MCP server. |

Reads use the SDK's dictionary mode, so flow definitions are stored exactly as Klaviyo sends
them, including fields the SDK does not model yet. Writes go through the SDK's typed request
models (`FlowActionUpdateQuery`, `FlowCreateQuery`); a test checks that this round trip changes
nothing. The SDK sets the revision header and retries 429/5xx responses; on top of that, the
client paces calls to each endpoint's published rate limits, passes the environment's proxy
and CA settings to the SDK (it does not read them itself), and turns API and network failures
into short messages with a hint (for example, which scope a 403 needs).

## Run it locally

Requirements: Python 3.12+ and [uv](https://docs.astral.sh/uv/).

```bash
git clone <this repository>
cd flow-wind-tunnel
uv sync --all-extras
```

**Demo, no Klaviyo account needed** (about 20 s):

```bash
uv run windtunnel demo --out report.html
```

Open `report.html` in a browser. Then trace Maya:

```bash
uv run windtunnel trace src/windtunnel/data/demo_account.json --profile maya
```

**Your own account.** Create a private API key (Settings → API keys → Create Private API Key
→ Custom Key) with read access to Flows, Segments, Lists and Metrics. `apply --yes` also needs
read/write access to Flows; Klaviyo cannot add scopes to an existing key, so use a separate key
for writing:

```bash
export KLAVIYO_API_KEY=pk_your_key_here
```

```bash
uv run windtunnel pull --out snapshot.json
```

```bash
uv run windtunnel audit snapshot.json --report report.html --json findings.json
```

```bash
uv run windtunnel fix snapshot.json --out fixed.json --report fix-report.html
```

```bash
uv run windtunnel apply snapshot.json fixed.json --mode draft
```

The last command is a dry run that prints each request; add `--yes` to send them. The key is
read only from the environment and is never logged or written to disk. `audit --fail-on
warning` exits non-zero, so it can gate changes in CI.

**MCP server**, for Claude Desktop or any MCP client:

```json
{
  "mcpServers": {
    "flow-wind-tunnel": {
      "command": "uv",
      "args": ["--directory", "/path/to/flow-wind-tunnel", "run", "windtunnel", "mcp"]
    }
  }
}
```

Pass a snapshot path after `mcp` to serve your own account (default: the demo). Tools:
`list_flows`, `get_action`, `lint_account`, `simulate_change`, `propose_fixes`,
`trace_profile`. All are read-only and none of them calls Klaviyo; `simulate_change` returns
the exact `PATCH` request that would make the change.

## Rules

| Rule | Severity | Checks | Auto-fix |
|---|---|---|---|
| WT001 | error | Broken structure: missing entry, links to unknown actions, cycles, unreachable steps | |
| WT002 | error | A message in a behavioural, list or segment flow is marked transactional (it skips consent and Smart Sending) | yes |
| WT003 | info | Smart Sending is off on a message | |
| WT004 | warning | An abandonment flow has no "stop if they converted" condition | yes |
| WT005 | warning | A lower-intent flow does not step aside when the shopper shows higher intent | yes |
| WT006 | info | A message is draft or manual, so it never sends | |
| WT007 | info | Features that were not modelled exactly, with counts | |
| WT101 | warning | Shoppers over the message-pressure threshold, and the flow pairs responsible | |
| WT102 | error | High-intent messages silently suppressed by lower-intent mail | yes |
| WT103 | error | Reminders sent after the customer had already bought | |
| WT104 | info | Steps or branches no simulated shopper reached | |

WT103 has no direct fix of its own; the WT004 fix removes it. Messages that a flow only reaches after the customer bought (the NO side of a "Placed Order zero times since starting this flow" split, such as a thank-you email) are left out of both rules. Fixes to an A/B test are made to its main message and to every variation.

## Accuracy and limits

Read this before trusting a number.

- **Tested on a live Klaviyo account, at small scale.** In December 2026, four test profiles went
  through test flows over two short runs, with the predictions written down first. All 10 email
  outcomes that could be compared (sent or not sent) matched. Klaviyo's own skip log confirmed
  that a welcome email blocked a checkout reminder through Smart Sending, and that the flow
  filter is checked again when an email comes due. Creating draft copies and patching a flow in
  place both worked.
- **What the live test did not show.** One more profile outcome could not be used as planned,
  because Klaviyo's bot protection suppressed that profile; the email was not sent, as predicted,
  but for a different reason (the simulator now reports that reason). Two skip reasons were not
  looked up. Daylight-saving changes and SMS were not tested. Four profiles support the rules;
  they say nothing about how often these problems occur in a real store.
- **Single rules were tested too, and some were wrong.** 18 small flows each checked one rule, again
  with predictions recorded first. 14 matched and 4 did not. All 7 rules backed
  by Klaviyo's documentation matched; 4 of the 11 assumptions were wrong: whether the
  triggering event counts as "since starting this flow", missing true/false properties, the old
  "has not been in this flow" filter, and random splits. All four are fixed, but the assumptions
  that remain untested deserve the same doubt. [docs/VERIFY.md](docs/VERIFY.md) has every result.
- [docs/SEMANTICS.md](docs/SEMANTICS.md) labels every simulation rule as *spec*, *help center*
  (with a link to the article) or *assumption*. Smart Sending (windows, per-channel countdowns,
  transactional exemptions) and per-step profile-filter checks follow Klaviyo's help-center
  articles. The most consequential remaining assumption is the order of checks before a send.
- Not modelled, and reported as unknown when present: price-drop, low-inventory and
  custom-object triggers, code actions, funnel conditions, predictive analytics, anniversary
  date filters. A/B tests are simulated as their main variant.
- Synthetic shoppers approximate behaviour; they don't reproduce a store's real traffic. The
  tool is best at *relative* questions (is this change better or worse, and for whom?) and at
  finding structural mistakes. It is weaker at forecasting absolute volumes.

## Testing and quality

```bash
uv run pytest --cov=windtunnel
```

```bash
uv run ruff check . && uv run ruff format --check . && uv run mypy src tests
```

- Unit tests for every filter operator and condition type, including three-valued logic and
  unknown reporting.
- Engine tests for delays across DST, re-entry, every trigger type, Smart Sending,
  transactional, consent, splits, campaigns, list updates and cycle detection.
- A property-based test (Hypothesis) checking determinism and invariants on random populations.
- **Stress test** ([tests/stress.py](tests/stress.py); a small slice runs in CI):
  - *Random valid accounts:* a separate checker recomputes every step of every shopper from the raw
    flow JSON (who enters, which branch, when a delay ends, sent or skipped and why) and must agree
    with the simulator. Last full run: 3,000 accounts, no disagreements. The checker is tested too:
    bugs planted in the simulator must make it complain.
  - *Damaged accounts:* missing fields, wrong types, dangling links, loops. The audit must finish
    and must not crash. Last full run: 10,395 damaged flows, no crashes or hangs.
  - *Scale:* a 5,000-step flow, one profile with 5,000 events, 100 flows at once, and 20,000
    shoppers. An audit of the demo account with 100,000 shoppers (the maximum) took about 3 minutes
    and 1.4 GB of memory.
  - *What it found, now fixed:* the fix planner skipped a needed "has not ordered" condition when
    the message already had it as one side of an OR; "no orders over $100" was read as "no orders";
    a delay passing through the hour skipped by daylight saving ended an hour late; a flow that
    re-adds people to its own trigger list never finished; one malformed or looping flow crashed
    the whole audit; and some unreadable settings were ignored without a warning.
  - *What it cannot show:* that Klaviyo itself behaves this way. The simulator and the checker
    share one reading of Klaviyo's rules; only [the live tests](docs/VERIFY.md) check that reading, and
    they found errors that this test had passed.
  - Run it with `uv run python tests/stress.py --accounts 3000` (about 5 minutes on 4 cores).
- Golden tests on the demo account: planted issues are found, the fix plan converges, a
  second plan proposes nothing, and Maya's story holds.
- Client tests against a local fake Klaviyo server (the SDK's real HTTP stack, no mocks):
  auth and revision headers, pagination cursors, 429 retries, error details, request bodies,
  unreachable hosts, rate limiting, and `windtunnel pull` end to end.
- **Schema conformance:** the demo account, every fixed flow and every create payload are
  validated against Klaviyo's published OpenAPI schema (downloaded at test time).
- MCP tests in-process and over a real stdio connection.
- mypy in strict mode; ruff; CI on Python 3.12 and 3.13 (`.github/workflows/ci.yml`).

## How AI was used

- **Building it:** this project was developed with Claude Code (Anthropic) as an AI coding
  assistant. It was used for research (reading Klaviyo's OpenAPI spec and documentation),
  design discussion, writing code, tests and documentation, and reviewing the results.
- **My role (the author):** Claude Code wrote the code; I directed the work and checked it.
  - *Design:* I guided the overall system design: simulate all flows together instead of one at a
    time, re-test every proposed fix on the same shoppers, and make writing to Klaviyo opt-in
    (a dry run first, then draft copies by default).
  - *Direction:* I decided what to test on a real account and approved the steps that changed it:
    setting flows live, creating draft copies, patching a flow, and repeating a test whose first
    result was inconclusive. I required mismatches to be reported, not hidden.
  - *Verification:* The live tests ran on my own Klaviyo account and test addresses, with my
    approval; Claude Code wrote and ran the scripts and compared the results with the predictions.
    I looked up Klaviyo's skip reasons in its interface, which the API does not expose, and
    checked the tool's edits in Klaviyo's flow builder.
  - *Tests:* I reviewed the automated tests to make sure they check real behaviour, and had a
    stress test built to look for gaps. What it found and fixed is listed under
    [Testing and quality](#testing-and-quality); the known remaining gaps are under
    [Accuracy and limits](#accuracy-and-limits).
- **At runtime:** the simulator, linter and fix planner use **no AI model**. They are
  deterministic code, so their answers are reproducible and explainable. AI enters only as a
  *client*: an agent can call the MCP tools to check a change before it makes it.

## Third-party and pre-existing materials

| Material | Use | License |
|---|---|---|
| [pydantic](https://github.com/pydantic/pydantic) | Snapshot models | MIT |
| [klaviyo-api](https://github.com/klaviyo/klaviyo-api-python) (Klaviyo's official Python SDK) | All Klaviyo API calls | MIT |
| [urllib3](https://github.com/urllib3/urllib3) (used by the SDK) | Network error handling | MIT |
| [Typer](https://github.com/fastapi/typer) | CLI | MIT |
| [Rich](https://github.com/Textualize/rich) | Terminal output | MIT |
| [Jinja2](https://github.com/pallets/jinja) | HTML report template | BSD-3-Clause |
| [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk) (optional) | MCP server | MIT |
| pytest, pytest-cov, ruff, mypy, jsonschema (development only) | Testing and checks | MIT |
| Hypothesis (development only) | Property-based tests | MPL-2.0 |
| [Klaviyo OpenAPI spec](https://github.com/klaviyo/openapi) | Read to implement the API client and flow schema; downloaded at test time to validate fixtures (not included in this repository) | Klaviyo's terms |
| Claude Code (Anthropic) | AI coding assistant during development (see above) | Anthropic's terms |

No pre-existing code by the author was used. The demo account, its brand and every profile are
fictional and generated by `scripts/build_demo_snapshot.py` and `src/windtunnel/population.py`.
No Klaviyo customer data or third-party personal data is included.

## Project layout

```
src/windtunnel/
  snapshot.py     account snapshot (raw Klaviyo JSON)    engine.py      discrete-event simulator
  model.py        flow definition → typed graph           conditions.py  filters, three-valued logic
  state.py        profiles, events, deliveries            population.py  synthetic shoppers
  analysis.py     metrics                                 rules.py       lint rules and fix proposals
  fixes.py        edits to raw definitions                plan.py        audit, fix planner, comparison
  report.py       HTML report (+ templates/)              klaviyo.py     API client
  agent.py        what-if service for agents              mcp_server.py  MCP tools
  cli.py          `windtunnel` command
docs/SEMANTICS.md   every simulation rule and its source
docs/VERIFY.md      live-account test: checklist, predictions and results
examples/           reproducible snippets
tests/              unit, property, golden, HTTP, schema and stress tests
```

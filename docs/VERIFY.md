# Verifying against a live Klaviyo account

Everything in this repository has been tested against Klaviyo's published OpenAPI spec and
mocked HTTP responses. **None of it has yet been run against a live Klaviyo account.** This
checklist closes that gap. Do it on a free account, using only your own email addresses and
phone numbers (the hackathon rules forbid third-party personal data).

Record each result in the table at the bottom and update [SEMANTICS.md](SEMANTICS.md) when an
assumption turns out to be wrong.

## 0. Set up

1. Create a free Klaviyo account and a **private API key**: organization name (lower left) →
   Settings → API keys → Create Private API Key → Custom Key. Give it **Read** access to Flows,
   Segments, Lists and Metrics (for `pull`), and **Read/Write** to Events if you will send the
   test events in item 3. Copy the key from the confirmation page: Klaviyo never shows it
   again, and a key's scopes cannot be edited later
   ([help article](https://help.klaviyo.com/hc/en-us/articles/7423954176283)), so step 4 uses
   a second key. Each endpoint's scope comes from the spec.
2. Set the key in your shell (never commit it):

   ```bash
   export KLAVIYO_API_KEY=pk_your_key_here
   ```

3. The synthetic customers use four metrics: **Viewed Product, Added to Cart, Started Checkout,
   Placed Order** (the demo also uses a list named **Newsletter**). If your account does not
   have them yet, send one event of each for a profile that is your own address, using
   `POST /api/events` (scope `events:write`), so the metrics exist. Without them, `audit`
   stops with "Cannot build synthetic customers". `windtunnel track` sends one event;
   `--backfill` records it without triggering any flow:

   ```bash
   uv run windtunnel track --email you@yourdomain --metric "Placed Order" \
       --prop "ProductName=Summit Down Parka" --prop '$value=249' --backfill
   ```

   Synthetic shoppers join the list named **Newsletter** if there is one; otherwise the list
   that triggers a live list-triggered flow (on a new account, usually **Email List**).
4. In the Klaviyo UI, build these small flows. Leave their messages in **draft** or **manual**
   until step 3.
   - *Welcome*: list trigger, email, delay "1 day until 10:00", email.
   - *Browse*: Viewed Product trigger, 1 h delay, email.
   - *Checkout*: Started Checkout trigger, 2 h delay, email, conditional split on "Placed Order
     zero times since starting this flow", email on each side.
   - *Birthday*: date trigger on a `birthday` profile property, sent at a time of day you choose.
   - Add one **list-update** action ("add to list") and one **A/B test** email to any flow.

## 1. Pull: does the read path work?

```bash
uv run windtunnel pull --out snapshot.json
uv run windtunnel audit snapshot.json --report report.html
```

Check:

- [ ] Every flow appears in `snapshot.json` with a non-empty `definition`.
- [ ] `audit` reports `exact` (no WT007 finding) for these flows. Any unknown feature it lists
      shows exactly what Klaviyo returned that the simulator does not model yet.
- [ ] Date trigger: note the exact format of `trigger_time` (the demo uses `"09:00:00"`) and the
      value of `timezone`.
- [ ] list-update action: is `on_execution` `true` for "add to list"? (SEMANTICS assumes it is.)
- [ ] A/B test: where is the variant stored, and does `main_action` hold the control?

## 2. Settings that the simulator takes as configuration

- [ ] Your account's Smart Sending windows for email and SMS (the simulator defaults to 16 h and
      24 h; change `SimConfig.smart_sending_hours` if they differ).

## 3. Fidelity: does the simulator predict what Klaviyo does?

Set the flows' messages to **live**. Using profiles that are your own addresses (for example
`you+wt1@yourdomain`), send the same event sequence that `maya_scenario` in
`src/windtunnel/population.py` uses: join the list, Viewed Product, Added to Cart, Started
Checkout, and the next day Placed Order. Send the events with `POST /api/events` (scope
`events:write`) or from your test store. Then compare:

- [ ] The messages each profile actually received (shown on the profile's activity feed in
      Klaviyo) against `uv run windtunnel trace snapshot.json --profile maya`, adjusted to your
      timings.
- [ ] Specifically: was the checkout reminder skipped by Smart Sending when a browse or welcome
      email had gone out within the window? This is the behaviour the whole project rests on.
- [ ] Is the flow filter re-checked before each step (a profile that stops matching leaves)?
- [ ] Does a 1-day delay across a DST change keep the wall-clock time? (Only testable near a DST
      change; otherwise mark "not tested".)

A useful target: the predicted sent/skipped decision matches reality for at least 90% of
message steps across 3 flows. If it does not, the README must say so and the pitch should lean
on the static rules and the collision map instead of exact predictions.

## 4. Write path

Klaviyo does not let you add scopes to an existing key, so create a second private key with
**Read/Write** access to Flows (plus Read to Segments, Lists and Metrics) and set
`KLAVIYO_API_KEY` to it for this step. Delete it afterwards if you no longer need it.

```bash
uv run windtunnel fix snapshot.json --out fixed.json --report fix-report.html
uv run windtunnel apply snapshot.json fixed.json --mode draft          # dry run: prints the requests
uv run windtunnel apply snapshot.json fixed.json --mode draft --yes    # creates copies
```

- [ ] The copies are created. Note the **flow-level** status Klaviyo gives a flow created
      through the API (the create endpoint takes no status). Every action in a copy is set to
      `draft` either way, so a copy cannot send.
- [ ] The copies look right in the flow builder, with the added filters and Smart Sending changes.
- [ ] Only then, and only on a test flow: `--mode patch --yes` edits the action in place.
      Confirm the change in the UI.

## Results

| Check | Result | Date | Notes |
|---|---|---|---|
| Read key works (`pull`) | Pass | 2026-12-24 | New free account: 0 flows, 11 built-in metrics, 3 lists (Email List, Text Messaging List, Preview List), 4 default segments. The 4 live segment definitions evaluate with no unknown features. The account also has metrics named `$started_checkout` and `$placed_order`, which the simulator ignores (it matches names exactly). |
| Test metrics created (`track --backfill`) | Pass | 2026-12-24 | All four appeared in a second `pull` within ~20 s. |
| Definitions pulled | | | |
| `trigger_time` format | | | |
| `on_execution` meaning | | | |
| Smart Sending windows | | | |
| Maya sequence matches trace | | | |
| Checkout reminder suppressed as predicted | | | |
| Flow filter re-checked per step | | | |
| API-created flow status | | | |
| Draft copy created and correct | | | |
| Patch applied | | | |

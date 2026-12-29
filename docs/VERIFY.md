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

   Or create them through the API (needs a key with Flows, Templates and Lists write access;
   every action is created in draft):

   ```bash
   uv run python scripts/build_test_flows.py          # dry run
   uv run python scripts/build_test_flows.py --yes
   ```

   It builds *Welcome* on the account's **Email List**, gives *Browse* a flow filter ("Placed
   Order zero times since starting this flow") and a list-update step, starts *Birthday* with
   the `target-date` anchor the API requires in every date-triggered flow, and leaves the A/B test
   out: add it to *Checkout #1* in the UI, so the next `pull` shows what the UI stores. (The
   spec defines both `ab-test` and `content-experiment` actions; the simulator models only
   `ab-test` and would report the other as unknown.)

## 1. Pull: does the read path work?

```bash
uv run windtunnel pull --out snapshot.json
uv run windtunnel audit snapshot.json --report report.html
```

Check:

- [x] Every flow appears in `snapshot.json` with a non-empty `definition`.
- [x] `audit` reports `exact` (no WT007 finding) for these flows. Any unknown feature it lists
      shows exactly what Klaviyo returned that the simulator does not model yet.
- [x] Date trigger: note the exact format of `trigger_time` (the demo uses `"09:00:00"`) and the
      value of `timezone`.
- [x] list-update action: is `on_execution` `true` for "add to list"? (Yes.)
- [x] A/B test: where is the variant stored, and does `main_action` hold the control? (Checked for
      a test created through the API, not one built in the UI.)

## 2. Settings that the simulator takes as configuration

- [ ] Your account's Smart Sending windows for email and SMS (the simulator defaults to 16 h and
      24 h; change `SimConfig.smart_sending_hours` if they differ).

## 3. Fidelity: does the simulator predict what Klaviyo does?

Set the flows' messages to **live**. Using profiles that are your own addresses (for example
`you+wt1@yourdomain`), send the same event sequence that `maya_scenario` in
`src/windtunnel/population.py` uses: join the list, Viewed Product, Added to Cart, Started
Checkout, and the next day Placed Order. Send the events with `POST /api/events` (scope
`events:write`) or from your test store. Then compare:

- [x] The messages each profile actually received (shown on the profile's activity feed in
      Klaviyo) against `uv run windtunnel trace snapshot.json --profile maya`, adjusted to your
      timings.
- [x] Specifically: was the checkout reminder skipped by Smart Sending when a browse or welcome
      email had gone out within the window? This is the behaviour the whole project rests on.
- [x] Is the flow filter re-checked before each step (a profile that stops matching leaves)?
      Yes, it is re-checked when an email comes due. Whether the profile then leaves the flow or
      only has its steps skipped was not shown (see Results).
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

- [x] The copies are created. Note the **flow-level** status Klaviyo gives a flow created
      through the API (the create endpoint takes no status). Every action in a copy is set to
      `draft` either way, so a copy cannot send.
- [x] The copies look right in the flow builder, with the added filters and Smart Sending changes.
      (Looked at for the checkout copy; the browse copy was checked through the API only.)
- [x] Only then, and only on a test flow: `--mode patch --yes` edits the action in place.
      Confirm the change in the UI.

## Predictions, recorded before the live test

From the simulator, for the flows `scripts/build_test_flows.py` creates (all live, Smart
Sending 16 h, profile timezone = account timezone, America/Los_Angeles). T0 is when wt1 joins
Email List. Only Welcome #2 depends on T0's time of day (checked for 13:00 and 20:00).

| Profile | Stimuli (minutes after T0) | Predicted |
|---|---|---|
| wt1 | joins Email List 0, Viewed Product 5, Added to Cart 20, Started Checkout 30 | Welcome #1 **sent** at 0; Browse #1 **skipped, Smart Sending** at 65; Checkout #1 and Checkout #2 **skipped, Smart Sending** at 150; Welcome #2 at 10:00 on the next calendar day: **sent** if that is 16 h or more after Welcome #1 (T0 at or before 18:00), otherwise **skipped, Smart Sending** |
| wt2 | Started Checkout 40, Placed Order 70 | Checkout #1 **sent** at 160 (after the order: the flow has no exit); split takes the NO path; "Thanks for your order" **skipped, Smart Sending** at 160 |
| wt3 | Viewed Product 45, Placed Order 65 | Browse #1 **skipped, flow filter** at 105; list update **skipped, flow filter** (not added to WT Browsers) |

Added at T+4 min of the live run, before any of these outcomes was due: the same simulation also
predicts that **wt1 is added to WT Browsers at 65** (only the Browse email is skipped by Smart
Sending; the list update after it runs). The live run used **WT Checkout (A/B)** in place of WT
Checkout (same steps, Checkout #1 as an A/B test). T0 was 16:01:26 PST on 2026-12-24, so Welcome
#2 is predicted **sent** at 10:00 on 2026-12-25.

### Flow filter re-test (recorded 2026-12-28, before any event was sent)

wt3's result was spoiled by bot suppression (see Results), so the flow-filter check is repeated on
WT Browse alone, set live for about 70 minutes. Browse #1 now also carries the WT005 message
filters patched in during step 4 (no Added to Cart / Started Checkout since flow start); nobody
does either here, so they should not matter. wt4 is a new profile, checked for suppression before
the start; wt2 is an existing unsuppressed profile doing the same thing; wt1 is the control.

| Profile | Stimuli (minutes after T0) | Predicted at 60 |
|---|---|---|
| wt4 | Viewed Product 0, Placed Order 20 | Browse #1 **skipped, flow filter**; not added to WT Browsers |
| wt2 | Viewed Product 0, Placed Order 20 | Browse #1 **skipped, flow filter**; not added to WT Browsers |
| wt1 | Viewed Product 0 (second entry to the flow) | Browse #1 **sent** |

wt1 has been through WT Browse before, so its result also depends on the flow allowing re-entry
(the API returns no `reentry_criteria`, which the simulator reads as "allowed").

### Rule tests (recorded 2026-12-28, before anything was set live)

**Results are [below](#rule-test-results). This section is left as it was written before the run,
including the four predictions that turned out wrong.**

The live runs above checked whole journeys. These check single rules, most of them modelling
choices no live run has tested. `scripts/build_rule_tests.py` created 18 flows in the test account
(**all draft**) and one empty list, "WTR Rule List". Each flow writes its outcome to a `wtr_...`
profile property that the API can read, so no screenshots are needed. Only flow 03 contains an
email, and it is predicted not to send.

The plan, per test profile (wt1, wt2 and wt4 all do the same; wt3 is suppressed and left out), in
minutes after T0. Events carry a `wt_case` property that starts only the flow meant for it, and no
order value. "Cleared" means the runner sets the property to `cleared`, so a second run shows.

| Minute | What the runner does |
|---|---|
| -5 | Set `wtr_gate` = open, `wtr_split_input` = yes, `wtr_branch_input` = both, `wtr_fresh` = old |
| 0 | One event for each event-triggered flow; add to WTR Rule List |
| 4 to 5 | Clear both list properties, then add to the list again (already a member); close `wtr_gate` |
| 10 | Clear 13 and 14; second events for 15 and 17 |
| 15 | Reopen `wtr_gate`; second event for 13. Flow 07 takes the profile off the list |
| 20 | Clear 15; add to the list again (a real re-join); third event for 17 |
| 30, 70 | Second and third events for 14 |

Predictions are simulator output (`--predict`), identical for the flows as sent and as Klaviyo
stored them. "Known" says what already supports the rule.

| Flow | Rule | Predicted | If the rule is wrong | Known |
|---|---|---|---|---|
| 01 filter fails then passes | A step whose flow filter fails is skipped, the person stays, delays still run | a **ran**; b **never set**; c and d **ran** by 35 | b set: property updates are not filtered. Only d: the delay was skipped. Neither c nor d: removed from the flow | Help center (skip and stay); delays assumed |
| 02 split while filter fails | Splits are not filtered | **yes** by 25 | Not set, or `no` | Assumed |
| 03 message filter fails | A failed message filter skips the email only | **ran**, no email | Not set, or an email arrives | Help center |
| 04, 05 both branches match | The first matching branch wins, in either order | **first** in both | `second` in one: some other priority | Help center |
| 06 rejoin list, default | Joining twice does nothing; no re-entry by default | **in** at 3; **cleared** at 9 and 25 | `in` at 25: re-entry was allowed | Help center |
| 07 rejoin list, allowed | Same, but a real re-join enters again | **in** at 3; **cleared** at 9; **in** at 25 | `in` at 9: adding a member again counts. `cleared` at 25: an API re-join does not count | Help center; "already a member" assumed |
| 08 missing property, not equals | A missing property passes "is not x" | **yes** | `no` | Assumed |
| 09 missing property, not contains | Same for "does not contain x" | **yes** | `no` | Assumed |
| 10 missing property, is false | A missing property is not "false" | **no** | `yes` | Assumed |
| 11 missing property, less than | A missing property is not "less than 5" | **no** | `yes` | Assumed |
| 12 trigger event counts | "Since starting this flow" includes the event that started it | **yes** at 9 | `no` | Assumed |
| 13 not in this flow | "Has not been in this flow" ignores the current run but blocks the next | **ran** at 9; **cleared** at 25 | Not set at 9: the run blocks itself. `ran` at 25: no block | Assumed |
| 14 re-entry after 1 hour | Blocked at 30, allowed at 70 | **in** at 4; **cleared** at 35; **in** at 75 | `in` at 35, or `cleared` at 75 | Spec |
| 15 two runs at once | A second run can start while the first is waiting | **ran** at 19; **cleared** at 23; **ran** at 30 | `cleared` at 30: one run at a time | Assumed |
| 16 wait 0 days until 00:05 | A time already past today means tomorrow | **not set** at 60; **ran** the next day | Set at 60: the step continues at once | Assumed |
| 17 random sample repeats | The same person always takes the same path | Exactly **one** of the two path properties set after 3 runs | Both set: re-drawn each time | Assumed |
| 18 update seen by next step | A split right after an update sees the new value | **yes** | `no`: the update lags | Assumed, and doubtful (Klaviyo advises a delay between updates) |

Reading the results:

- Each flow is one rule, not 18 independent pieces of evidence for the whole simulator, and three
  profiles doing the same thing guard against flukes, not against a misread rule.
- 17 has a blind spot: if Klaviyo re-draws each time, one person still gets the same path three times
  with probability 1/4, so all three do with probability 1/64.
- 04, 05 and 03 confirm documented behaviour. 18 is the prediction most likely to be wrong.
- 16 needs its flow to stay live until 00:05 the next day; the rest finish in about 75 minutes.
- Not covered: segment triggers (the key cannot create segments), the order of the send checks (seen
  only in the UI), campaigns, SMS, and daylight saving (March).

Building these flows already found two simulator errors, fixed before the predictions were made:
list and segment flows without re-entry criteria were treated as "re-entry allowed" (Klaviyo's
default is no re-entry), and properties set by a flow in Klaviyo's `properties['name']` form were
stored under the wrong name, so later steps did not see them. The stress test had missed both,
because its checker shared the first mistake and its accounts used the wrong form for the second.

### Rule test results

Run on 2026-12-28 with wt1, wt2 and wt4. T0 was 14:02:50 PST. The runner read every property about
every 15 seconds. All three people gave the same result in every flow.

**14 rules matched and 4 did not** (flow 16 finished on 2026-12-29). Every
rule with help center or spec support matched (7 of 7). Of the 11 that were assumptions, 7 matched
and 4 were wrong.

| Flow | Predicted | Klaviyo | |
|---|---|---|---|
| 01 filter fails then passes | a, c and d ran; b never set | Same | Match |
| 02 split while filter fails | `yes` | `yes` | Match |
| 03 message filter fails | next step ran, no email | Same; no Received Email event | Match (one of three at 6 min, not by 5) |
| 04, 05 both branches match | `first` in both | `first` in both | Match (2 flows) |
| 06 rejoin list, default | no second entry | No second entry | Match |
| 07 rejoin list, allowed | re-adding a member: nothing; real re-join: enters | Same | Match |
| 08, 09 missing, not equals / not contains | `yes` in both | `yes` in both | Match (2 flows) |
| **10 missing, is false** | `no` | **`yes`** | **Wrong** |
| 11 missing, less than | `no` | `no` | Match |
| **12 trigger event counts** | `yes` | **`no`** | **Wrong** |
| **13 not in this flow** | second run blocked | **Second run went through** | **Wrong** |
| 14 re-entry after 1 hour | blocked at 30, allowed at 70 | Same | Match |
| 15 two runs at once | both ran | Both ran | Match |
| 16 wait 0 days until 00:05 | not set at 60; set the next day | Not set at 77 min; set for all three when read at 00:15 on 2026-12-29 | Match (see below) |
| **17 random sample repeats** | always the same path | **Both paths, for all three people** | **Wrong** |
| 18 update seen by next step | `yes` | `yes` | Match (one of three at 6 min, not by 5) |

Flow 16's time is indirect: nothing was watching at midnight. Klaviyo's "last updated" times for the
three profiles are 00:06:17, 00:06:22 and 00:06:37, which fits a step that came due at 00:05. The
flow was then set to draft; all 25 flows in the account are drafts.

What the four misses were, and what changed in the simulator:

- **12 matters most.** The simulator counted the event that started a flow as "since starting this
  flow". Any order-triggered flow with Klaviyo's own recommended filter, "Placed Order zero times
  since starting this flow" (winback, for example), would have been simulated as sending nothing.
  The help center does say people "initially pass" such a filter; the rule should not have been an
  assumption.
- **10:** in a flow, a missing property counts as false. While checking this, the help center showed
  that **segments** do the opposite and leave such people out of every condition except "is not
  set". The simulator had used one rule for both; it now has two. The segment rule is not tested live.
- **13:** Klaviyo replaced this filter with re-entry criteria. A flow created through the API with
  the filter alone let the same people in again after 15 minutes. The simulator now follows the
  re-entry criteria when a flow states them and otherwise marks the result as not exact. One other
  explanation is not ruled out: this flow has no messages, so Klaviyo might count only people who
  were due a message.
- **17:** the sample is drawn again each time. Two paths of the same split now also draw
  independently, as the help center describes.

`tests/test_rule_tests.py` now holds what Klaviyo did, and the simulator must reproduce it. That
agreement is a regression test, **not** new evidence: the simulator was changed to fit. The demo
account's three "not in this flow" filters became the equivalent re-entry criteria; its numbers did
not change.

Limits: one run, three people doing the same thing, flows created through the API. Klaviyo took up
to about 7 minutes to run a step that was due at once (usually 1 to 3), so 18 does not show what
happens when two steps run within the same second.

## Results

| Check | Result | Date | Notes |
|---|---|---|---|
| Read key works (`pull`) | Pass | 2026-12-24 | New free account: 0 flows, 11 built-in metrics, 3 lists (Email List, Text Messaging List, Preview List), 4 default segments. The 4 live segment definitions evaluate with no unknown features. The account also has metrics named `$started_checkout` and `$placed_order`, which the simulator ignores (it matches names exactly). |
| Test metrics created (`track --backfill`) | Pass | 2026-12-24 | All four appeared in a second `pull` within ~20 s. |
| "Wait N days until a time" | **Fixed** | 2026-12-24 | Found before the live test, while recording predictions: the simulator moved to the *next* occurrence of the time after N × 24 h, so someone entering after 10:00 waited an extra day. Klaviyo's help center says such delays count calendar days (enter 4 PM, "wait 1 day until 3 PM" sends 3 PM the next day). Fixed; demo numbers in the README moved slightly (e.g. suppressed high-intent messages 260 ± 12 to 264 ± 14). **Confirmed live:** wt1 entered WT Welcome at 16:01:26 PST on 2026-12-24; Welcome #2 ("wait 1 day until 10:00") was received at 10:01:25 PST on 2026-12-25, the next calendar day, as the fixed simulator predicted (the old behaviour would have sent it on 2026-12-26). wt1 had no profile timezone, so Klaviyo used the account's (America/Los_Angeles). |
| Definitions pulled | Pass, with fixes | 2026-12-24 | 4/4 flows created through the API (flow status `draft`), all with non-empty definitions. The first `--yes` run failed on Birthday: *"A flow with a date trigger must have exactly one target date action"*; the builder now adds one. The default `audit` simulates only `live` flows, so it said nothing about these drafts; simulating them as live with the previous engine reported WT007 (not exact) for 3 of 4 flows: `target-date` not modeled, `trigger_days` and `secondary_value` flagged although Klaviyo fills them with no-op values (all seven days; 0 on hour delays, null on day delays). All three fixed (SEMANTICS.md); the same check is now exact. Klaviyo also added `internal_metric_id` to the date trigger, and gave every email its own copy of the template. |
| `trigger_time` format | Pass | 2026-12-24 | `"09:00:00"` with `timezone: "profile"` (echoed as sent), plus `trigger_days` with all seven days. The `target-date` action stores `target_time: "09:00:00"`, `timezone`, and `target_days`. |
| `on_execution` meaning | Pass: `true` = add | 2026-12-24 | Sent `true`, read back `true`. In the live run Klaviyo logged an *Added to List* event for wt1 (WT Browsers, `Flow ID` ULDhkN, `Flow Action ID` 130088455) at 17:07:43 PST, 77 s after the predicted 17:06:26. wt1 is a member of WT Browsers. |
| Re-entry on a list-triggered flow | Pass, after a fix | 2026-12-24 | WT Welcome was created with `reentry_criteria: {unit: alltime, duration: 1}` (the SDK model keeps it), but `GET /api/flows/{id}` returns no `reentry_criteria` for it. The simulator treated missing criteria as "re-entry allowed", which matters only if a profile re-joins Email List. **Corrected 2026-12-28:** Klaviyo's help center gives "No re-entry" as the default for list and segment flows, and the simulator now follows it. **Confirmed live 2026-12-28** (rule tests 06 and 07): no re-entry by default, and `{alltime, 0}` allows it. |
| A/B test storage | Pass (API-created) | 2026-12-24 | Not built in the UI: the API cannot change an action's type (*"You cannot change the type of an action"*) and the insert endpoint refuses A/B tests, so a copy of WT Checkout, **WT Checkout (A/B)**, was created with Checkout #1 as an `ab-test` and used for the live test (the original stays draft). Create requires at least 2 `variations` (the control is listed among them as well). Read back: `main_action` holds the control as a separate email with its own id; `current_experiment.variations` holds both variants, `allocations` is 50/50 keyed by action id, the experiment `name` sent was dropped (`null`), and `experiment_status` stayed `draft` after the action was set live (the UI's "Publish Test" starts it). What the UI stores was not checked. The simulator's model (run `main_action`) is exact for this shape. |
| Profile added with `POST /api/lists/{id}/relationships/profiles` enters a list-triggered flow | Pass | 2026-12-24 | wt1 (a new, never-subscribed profile) was sent Welcome #1 16 s after the add. The help center lists "manually adding profiles to a list" among paths that do not trigger a flow; the API add did. A never-subscribed profile received a flow email, as SEMANTICS.md assumes. Office 365 link scanning produced an Opened and a Clicked Email within a minute (Klaviyo marks the click `"Bot Click": true`). |
| Smart Sending windows | Not readable | 2026-12-24 | The API exposes only each message's `smart_sending_enabled`, not the account window. The live test assumes the 16 h default. The live run only bounds the email window: Welcome #2 was sent 17 h 59 min after Welcome #1, so the window is at most that; if wt1's Checkout #1 (2 h 29 min after Welcome #1) was skipped by Smart Sending, which the UI's Skipped tab would confirm, the window is longer than 2 h 29 min. Consistent with 16 h, not a measurement of it. Klaviyo's Skipped list has since confirmed Smart Sending for a checkout reminder at 6:32 PM, so the window is between about 2 h 29 min and 17 h 59 min. |
| Maya sequence matches trace | Sent/not-sent: 7 of 7; skip reason confirmed for 2 of 4 skips | 2026-12-24 | Live run, T0 16:01:26 PST. Sent as predicted: wt1 Welcome #1 (16:02:17, predicted 16:01:26) and wt2 Checkout #1 (18:42:09, predicted 18:41:26; the control email in `main_action`, as expected with the experiment unpublished). Then wt1 Welcome #2 at 10:01:25 PST on 2026-12-25 (predicted sent at 10:00:00, 17 h 58 min after Welcome #1, outside the assumed 16 h window). Not received, as predicted: wt1 Browse #1, Checkout #1, Checkout #2; wt2 "Thanks for your order". **What the API could not show:** *why* a message was not sent, and which way a split went. The account has no *Skipped Send* events at all (the metric exists, with 0 events, including for these skips), and the reporting API has no skip statistic. Klaviyo shows skip reasons only in the UI (message, View details, Recipient activity, Skipped). Without that, "skipped by Smart Sending" is consistent with what happened but not confirmed, and wt2's NO branch is not observable (on either branch no further email would be received). Observed send times ran 16 s to 85 s after the predicted minute. **Klaviyo's recorded reason (2026-12-28, from the UI's Skipped list for Browse #1):** wt1 was skipped for *Smart Sending* at 5:07 PM PST on 2026-12-24 (predicted 17:06:26), 65 minutes after Welcome #1: the predicted reason is right. (The screenshot is cropped below the Type dropdown; the account owner stated it was set to Smart Sending.) A checkout reminder is confirmed too (next row). The other checkout reminder and the thank-you email have not been looked up. wt3 is excluded: see the flow filter row. |
| Checkout reminder suppressed as predicted | **Pass** | 2026-12-24 | wt1 received no Checkout #1 or Checkout #2 (due 18:31:26 PST); its only email was Welcome #1 at 16:02:17, inside a 16 h window. wt1 was not suppressed (`can_receive_email_marketing: true`, no suppressions), had not placed an order, and both messages have Smart Sending on, so Smart Sending is the only skip reason in Klaviyo's documented list that fits. **Klaviyo's recorded reason (2026-12-28, screenshot):** *Skipped: Smart Sending*, wt1, 2026-12-24 6:32 PM PST (predicted 18:31:26). Welcome #1 was the only email wt1 had received, so a welcome email blocked a checkout reminder. (The screenshot does not name the email. It was sent in reply to a request for Checkout #1; Checkout #2 was due at the same moment, so it could be either, and both are checkout reminders.) |
| Flow filter re-checked per step (wt3, first run) | **Inconclusive**, see the re-test below | 2026-12-24 | wt3 entered WT Browse at 16:46:25 and placed an order at 17:06:26; Browse #1 (17:46:25) was not received and wt3 was not added to WT Browsers, as predicted. But Klaviyo suppressed wt3 at 16:46:27, one second after the profile was created by the Viewed Product event: *Manually Suppressed from Email Marketing*, `method: BOT_PROTECTION`, suppression reason `USER_SUPPRESSED`. (The help center says signup protections can suppress suspicious profiles this way without anyone acting; it does not say what triggers it. wt2, created the same way 5 min earlier, was not suppressed.) A suppressed profile would also not receive Browse #1, so this run cannot show that the flow filter was the reason. The list update not running would point to the flow filter only if Klaviyo keeps a suppressed profile in a flow and runs its non-email steps; that was not checked, so it is not evidence either way. **Klaviyo's recorded reason (2026-12-28, screenshot of the Skipped list):** wt3, *Person Suppressed*, 2026-12-24 5:47 PM. So the predicted outcome (not sent) held but the predicted reason (flow filter) did not. It also shows that Klaviyo kept the suppressed profile in the flow until the email step, so the list update that never ran needs another explanation than the profile leaving at suppression; the flow filter is the likely one, but Klaviyo did not report it. **Reason mismatch, fixed 2026-12-28:** given a suppressed wt3, the simulator said "flow filter", because it checks the filter before consent; Klaviyo reported the suppression. The re-test below showed that Klaviyo does re-check the filter at an email step, so for someone who fails both, it most likely reports the suppression; the simulator now does the same (evidence: this one profile). Which check Klaviyo runs first internally is still not shown. |
| Flow filter re-checked per step (re-test) | **Pass** (outcomes 3 of 3; reason confirmed by Klaviyo for both skips) | 2026-12-28 | T0 11:33:49 PST. wt4 and wt2 viewed a product, then ordered at 11:53:50; by 12:44 neither had received Browse #1 (due 12:33:49) or been added to WT Browsers. The control, wt1, viewed at the same time, did not order, and received Browse #1 at 12:34:56. All three could receive marketing email with no suppression at 11:33, 11:35 and 12:43, neither wt4 nor wt2 had received an email in the past 3 days (so Smart Sending does not explain it), and neither triggered the Browse #1 message filters. **Klaviyo's recorded reason (screenshot of Browse #1's Skipped list, Type *Skipped: Fails Flow Filters (2)*):** wt4 and wt2, both 2026-12-28 12:34 PM, Failed Filter "Has Placed Order zero times since starting this flow". Both the reason and the time match the prediction. The time also shows the filter was checked when the email came due, not when the order arrived at 11:53. Not shown: whether a profile that fails stays in the flow for later steps (the simulator's reading of the help center) or leaves it; neither being added to WT Browsers fits both. |
| Re-entry when `reentry_criteria` is missing (metric trigger) | Pass, one case | 2026-12-28 | WT Browse was created without `reentry_criteria` and the API returns none. wt1 entered on 2026-12-24 and again on 2026-12-28, and got Browse #1 the second time, so missing criteria did not block re-entry after about 4 days. Shorter gaps were not tested, and neither was the list-triggered case above. |
| API-created flow status | `draft` | 2026-12-24 | Every flow created through `POST /api/flows` came back with flow status `draft`. `PATCH /api/flows/{id}` with `status: live` and `PATCH /api/flow-actions/{id}` with `data.status: live` both worked. Setting a live flow back with `PATCH /api/flows/{id}` `status: draft` (2026-12-25) also set every action in it, including the A/B test's main action and variations, to `draft`. Going live again needs both steps. |
| Draft copy created and correct | Pass (API read-back; checkout copy also in the flow builder) | 2026-12-27 | Run against the WT test flows. They were draft by then, and `fix` audits only live flows, so `fix` ran on a local copy of a fresh `pull` with WT Welcome, WT Browse and WT Checkout (A/B) marked live (flows and actions) as they were during the live test; nothing in Klaviyo was changed for that. The plan had 6 edits on 3 actions: Browse #1 gets "Added to Cart" and "Started Checkout zero times since starting this flow"; Checkout #1 and Checkout #2 get "Placed Order zero times since starting this flow" and Smart Sending off. `apply --mode draft --yes` created **WT Browse [Wind Tunnel fix]** (V6mBtq) and **WT Checkout (A/B) [Wind Tunnel fix]** (Xrbhf8). A second `pull` shows both with flow status `draft`, every action and every A/B variation `draft`, the filters and Smart Sending settings exactly as planned (on the A/B test's main action and both variations), allocations 50/50, and the structure intact (no parse warnings, all steps reachable). **Four bugs found and fixed before writing:** (1) WT004 proposed "Placed Order zero times" on *Thanks for your order*, which sits on the split's buyers side, so it could never have sent; messages reachable only after conversion are now left out of WT004 and WT103. (2) Fixes to an A/B test changed only `main_action`, not the variations Klaviyo sends once the test runs. (3) The draft copy forced `draft` on the main action but not on the variations, and kept the main action's and variations' source ids. (4) The dry run printed one line per changed action instead of one per copied flow. **Flow builder (2026-12-28, screenshot of the checkout copy):** Checkout #1 is tagged *Additional filters* and *A/B*, Checkout #2 *Additional filters*, neither *Smart sending*; Thanks for your order is tagged *Smart sending* with no filters; all three are Draft, with Checkout #2 on the split's Yes side and the thank-you on No. That matches the plan. The canvas does not show the filters' text or the two A/B variations' own settings; those are confirmed by the API read-back only. The Browse copy was not separately checked in the builder. |
| Patch applied | Pass (API read-back and flow builder) | 2026-12-27 | `apply --mode patch --yes` on one test flow only: WT Browse (draft), action 130088454 (Browse #1), from a fresh `pull`. The plan was the WT005 fix ("Added to Cart" and "Started Checkout zero times since starting this flow"), with the action's real status (`draft`) kept, so the patch changed only the message filters. One `PATCH /api/flow-actions/130088454` succeeded. A second `pull` shows the action still `draft` with the same message, the filters stored as sent except that Klaviyo adds `"metric_filters": null` to each condition, and every other flow and action unchanged. Re-planning on the patched account does not propose the Browse fix again; the low-level duplicate check now also ignores null fields, so the echoed form is never added twice. **Flow builder (2026-12-28, screenshot):** Browse #1's *Additional filters* reads "Person has **Added to Cart** zero times since flow start" AND "Person has **Started Checkout** zero times since flow start", which is what was sent; the UI joins the two condition groups with AND, as the simulator assumes. (The screenshot shows the filter panel only, not the flow name; it was taken after being asked to open WT Browse, and the Browse copy carries the same filters.) |

# Simulation semantics

This page lists every rule the simulator follows and where each one comes from. A simulator is
only as useful as it is honest about this, so every rule carries one of three labels:

| Label | Meaning |
|---|---|
| **Spec** | Read directly from Klaviyo's published OpenAPI spec, revision `2026-10-15` ([klaviyo/openapi](https://github.com/klaviyo/openapi)). `tests/test_fixture_schema.py` validates the demo account and every generated fix against that spec. |
| **Help center** | Stated in a Klaviyo help-center article, read directly on 2026-12-23 and linked in the row. These describe what Klaviyo says the product does; [VERIFY.md](VERIFY.md) still tests them on a live account. |
| **Assumption** | A modelling choice made here. Each one is listed in [VERIFY.md](VERIFY.md) with a test against a live account. |

When the simulator meets something it does not model, it does **not** guess. The condition
evaluates to `UNKNOWN`, the feature is counted in `unknown_features`, and the result is marked
`exact: false` (see [Unknowns](#unknowns)).

## Time

- Every simulation is a discrete-event simulation over `[start, start + days)`. Events at the same
  timestamp are processed in a fixed order: incoming stimuli (events, list joins, property
  changes, campaigns), then date-trigger entries, then flow steps, then periodic segment
  re-evaluation. Ties within a class keep insertion order. The same input always produces the
  same output (property-tested).
- Times are stored as UTC seconds. Delays and date triggers are computed in the **profile's**
  timezone.

## Triggers and entry

| Rule | Source |
|---|---|
| Supported triggers: metric, list, segment, profile-property date. A live flow with a custom-object date, price-drop or low-inventory trigger cannot start in the simulation, so it is counted as an unknown feature and the result is marked inexact. | Spec (`FlowDefinition.triggers`) |
| A flow has one trigger; extra triggers produce a parse warning and only the first is simulated. | Spec ("Only one trigger is supported") |
| Only flows with status `live` run by default (`SimConfig.include_flow_statuses`). | Assumption |
| Entry requires the re-entry criteria, the trigger filter (metric triggers, evaluated against the triggering event) and the profile filter. Failing any one means no entry. Metric trigger filters are checked only at entry; re-entry criteria only at entry. | [Help center](https://help.klaviyo.com/hc/en-us/articles/115002779051) (what is checked); Assumption (order) |
| Re-entry: `{unit: alltime, duration: 1}` blocks re-entry and `{alltime, 0}` allows it; `{N, hour/day/week}` allows re-entry N units after the previous entry. Missing criteria mean the trigger's default: **no re-entry** for list and segment flows, re-entry allowed for metric and date flows. | Spec (enum); [Help center](https://help.klaviyo.com/hc/en-us/articles/360003040052) (defaults); live: the API returned the criteria of flows created with `{alltime, 0}` and `{1, hour}` but nothing for a list flow created with `{alltime, 1}`, and one metric-flow re-entry was allowed (VERIFY.md); rule tests 06, 07 and 14 confirmed the list default, `{alltime, 0}` on a list flow, and `{1, hour}` |
| Someone can have several runs of the same flow going at once. | Live 2026-12-28 (rule test 15) |
| List trigger: fires when a profile joins the list; joining a list it is already on does nothing. | Live 2026-12-28 through the API (rule test 07) |
| Segment trigger: fires when a profile newly qualifies. Membership at the simulation start does not trigger. Time-based segments are re-evaluated every 6 h (`segment_refresh_hours`). | Assumption (Klaviyo's refresh timing is not published in the spec) |
| Events loaded as *history* (before the start) never trigger flows; they only feed conditions. | Design choice |
| Date trigger: fires `timedelta_value_before_date` days/weeks/months before the date, at `trigger_time` in the trigger's `timezone` (`"profile"` = the profile's own), repeating per `recurrence_frequency`. Changing the date property reschedules. `trigger_days` listing all seven days (what Klaviyo returns when none were chosen) restricts nothing; a shorter list is reported as unknown. | Spec (fields); Live pull 2026-12-24 (all seven days by default); Assumption (meaning of a shorter `trigger_days`, behaviour on 29 Feb) |

## Filters and conditions

| Rule | Source |
|---|---|
| A filter's condition groups are combined with **AND**; the conditions inside a group with **OR**. | Spec |
| The profile (flow) filter is checked again before each action. If it fails, **that action is skipped and the person moves on** to the next step, where it is checked again, so someone who qualifies later can still get a later message. Delays and splits are not gated. A live message to someone who also cannot receive marketing on that channel is recorded as "no marketing consent" rather than "flow filter"; it is skipped either way. | [Help center](https://help.klaviyo.com/hc/en-us/articles/115002779051) ("If they fail it before an action, that action is skipped, but they can move to the next step"); live 2026-12-28: re-check at an email step, and rule tests 01 and 02 (skipped steps do not end the run, delays still run, a conditional split still branches); which reason is reported: one suppressed email profile, live 2026-12-24 (VERIFY.md), Assumption for other channels and for unsubscribed profiles |
| A message's `additional_filters` are checked when the message is reached; failing them skips that message but the run continues. | Spec (field); [Help center](https://help.klaviyo.com/hc/en-us/articles/115002779051) ("they will continue in the flow"); live 2026-12-28 (rule test 03) |
| `profile-metric` with `timeframe_filter: flow-start` counts events after *this run* entered the flow. The event that started the flow is **not** counted, so "Placed Order zero times since starting this flow" works in a flow that an order starts. | Spec (`SinceFlowStartDateFilter`); [Help center](https://help.klaviyo.com/hc/en-us/articles/360028374111) ("a profile initially passes that condition"); live 2026-12-28 (rule test 12; the simulator counted it before) |
| `profile-not-in-flow` as the **flow filter** is Klaviyo's old way to limit re-entry. If the flow states its re-entry criteria, those decide and the filter is ignored. If it does not, the filter is UNKNOWN for anyone who was in the flow within its timeframe. Anywhere else it is evaluated as written, ignoring the current run. | [Help center](https://help.klaviyo.com/hc/en-us/articles/360003040052) (re-entry criteria are "the single source of truth for flow entry behavior"; old filters were translated into them); live 2026-12-28 (rule test 13: a flow created with only the filter let people back in); Assumption (in splits and message filters) |
| `profile-sample` is drawn again for each run, each step and each path of a split. The draws are a hash of profile, flow, entry time, step and path, so runs are repeatable and comparisons use the same draws. | Live 2026-12-28 (rule test 17: all three people took both paths across three runs; the simulator always gave the same path before); [Help center](https://help.klaviyo.com/hc/en-us/articles/52369094030235) (each path's percentage applies to the profiles that reach it) |
| Email consent `never_subscribed` counts as able to receive marketing; `unsubscribed` and `suppressed` do not. SMS needs `subscribed`. | Spec (consent schema) |
| **Missing properties in flows:** pass `not-equals` and `not-contains`, pass "is false", and fail everything else, including "less than". | Live 2026-12-28 (rule tests 08 to 11; "is false" was wrong before); Assumption (other operators) |
| **Missing properties in segments:** match only "is not set". Null and empty text count as missing; `false` and 0 do not. | [Help center](https://help.klaviyo.com/hc/en-us/articles/14837232353691) (not tested live; the simulator used the flow rule for segments before 2026-12-28) |
| True/false conditions on a profile property also accept 1, "true", "t", "yes", "y" and 0, "false", "f", "no", "n", in any letter case. | [Help center](https://help.klaviyo.com/hc/en-us/articles/115005237648) |
| Funnel metric conditions, anniversary/calendar date filters, predictive-analytics conditions and consent-method filters are not modelled (UNKNOWN). | n/a |

## Actions

| Action | Simulated as | Source |
|---|---|---|
| `time-delay` | Waits `value` minutes/hours (absolute) or days (calendar days, so 9:00 stays 9:00 across DST). With `delay_until_time`, a delay of N ≥ 1 days resumes on the date N days after entry at that time, even if that is less than N × 24 h away; for 0 days it resumes at the next occurrence of that time. `secondary_value` 0 or null (what Klaviyo returns when unused) is ignored; any other value is reported as unknown. Then it advances to the next allowed weekday in `delay_until_weekdays`. | Spec (fields); [Help center](https://help.klaviyo.com/hc/en-us/articles/115003885212) (calendar days with a time of day: "enter at 4 PM, wait 1 day until 3 PM" sends 3 PM the next day; Tuesday + 2 days, Mon/Wed/Fri only, sends Friday); live 2026-12-29 (0 days until a time already past today waits for tomorrow, rule test 16); Assumption (across DST) |
| `target-date` | The "target date delay" anchor of a date-triggered flow: waits until the day of the date property that triggered this run (entry day plus the trigger's "before" offset; for months, the property's own day of the month) at `target_time` in its `timezone`, or moves on at once if that time has passed. Not gated by the flow filter. In any other kind of flow it is unknown. `target_days` other than all seven days is reported as unknown. | [Help center](https://help.klaviyo.com/hc/en-us/articles/360002732652) ("delays until a certain date"; only one per flow); Live create 2026-12-24 (the API rejects a date-triggered flow without exactly one, even one that starts on the date); Assumption (which occurrence it targets, behaviour when the time has passed) |
| `conditional-split` | Evaluates `profile_filter` now; follows `next_if_true` / `next_if_false`. | Spec |
| `trigger-split` | Evaluates `trigger_filter` against the event that started the run. | Spec |
| `multi-branch-split` | Branches are tried in order and the first whose filter matches is taken; an else-branch matches anything. If nothing matches, the run ends. | Spec (fields); [Help center](https://help.klaviyo.com/hc/en-us/articles/52369094030235) (first match wins; Klaviyo's own splits always have an "Everyone else" path); live 2026-12-28 (first match, rule tests 04 and 05); Assumption (ending when nothing matches) |
| `send-email` / `send-sms` / `send-push-notification` / `send-whatsapp` | Sends if, in order: the action's status is `live`; the profile can receive marketing on that channel (unless transactional); `additional_filters` pass; Smart Sending does not block. Otherwise the skip and its reason are recorded. | Spec (fields, status default `draft`); Assumption (order of checks) |
| `ab-test` | Simulated as its main variant (`main_action`). Variant differences are ignored. Fixes are written to the main action and every variation; a draft copy gives each of them a temporary id and sets it to draft. | Assumption |
| `update-profile` | Applies `profile_operations` (set/delete), then re-evaluates segments, which can start segment-triggered flows, and reschedules date triggers on that property. Custom properties are addressed as `properties['name']`, as in conditions. `create` and `update` both set the value. The next step sees the new value at once. | Spec (fields); live create 2026-12-28 (the API refuses a bare name); [Help center](https://help.klaviyo.com/hc/en-us/articles/360001768432) (`create`/`update`); live 2026-12-28 (rule test 18: a split right after an update saw the new value for all three people, though Klaviyo may take up to about a minute between steps, and the same article advises a one-minute delay between adjacent updates) |
| `list-update` | `on_execution: true` adds to `list_id` (which can start list-triggered flows); `false` removes. | Spec (fields); `true` = add confirmed live 2026-12-24 (VERIFY.md); the spec says the flag picks add or remove, but not which value is which |
| `send-webhook`, `send-internal-alert` | Logged; no effect on the profile. | Design choice |
| Anything else (`code`, `countdown-delay`, back-in-stock delay...) | Passed through and counted as unknown. Unsupported *branching* actions end the run, because the branch cannot be chosen honestly. | n/a |

Action status: only `live` actions send. `draft`, `manual` and `disabled` messages are skipped
with that reason. The spec's default status is `draft`, so a missing status means "does not
send". (Spec.)

## Smart Sending and transactional messages

| Rule | Source |
|---|---|
| A message with `smart_sending_enabled` (default `true`) is skipped if the profile received a non-transactional message on the **same channel** within the window. Skipped messages are not rescheduled. | Spec (field and default); [Help center](https://help.klaviyo.com/hc/en-us/articles/115002779311) (behaviour) |
| Default windows: 16 h email, 24 h SMS, 24 h push; each channel has its own window. SMS has separate windows after a campaign and after a flow message (keys `sms:campaign` and `sms:flow` override `sms`). Accounts can change all of these in `SimConfig.smart_sending_hours`. | [Help center](https://help.klaviyo.com/hc/en-us/articles/115002779311) |
| A message with `smart_sending_enabled: false` is never skipped by Smart Sending, and delivering it restarts the countdown. | [Help center](https://help.klaviyo.com/hc/en-us/articles/115002779311) |
| `transactional: true` messages are never skipped by Smart Sending and do not start a window. Transactional **email** reaches profiles without marketing consent (even suppressed ones); transactional **SMS still needs SMS consent**. | [Help center](https://help.klaviyo.com/hc/en-us/articles/115002779311), [help center](https://help.klaviyo.com/hc/en-us/articles/26024442679835) |
| Klaviyo lists abandoned cart and browse abandonment messages as promotional, allows transactional email/SMS only in metric-triggered flows (list/segment flows only through support), and never in welcome series. Rule WT002 flags transactional messages outside those cases. | [Help center](https://help.klaviyo.com/hc/en-us/articles/26024442679835) |
| Campaigns (`CampaignSend` stimuli) reach list/segment members, respect consent and, if enabled, Smart Sending. | Assumption |
| Every send records a `Received Email` / `Received SMS` event when the account has those metrics, so conditions on them work. | Assumption |

## Analysis definitions

These are definitions, not claims about Klaviyo, and they are adjustable in `analysis.Policy`.

- **Pressure:** the largest number of messages a profile received in any rolling 24 h window. A
  profile is *over threshold* at 3 or more. Transactional messages count by default, because the
  customer still receives them.
- **High-intent suppression:** Smart Sending skipped a message from a flow triggered by a
  higher-intent metric (Viewed Product < Added to Cart < Started Checkout), the message that
  blocked it came from lower- or no-intent mail, **and** the customer had not placed an order
  since entering the flow. The last condition matters: without it, most "suppressed checkout
  reminders" are customers who had already bought.
- **Post-conversion send:** a message from a flow triggered by an intent metric, delivered after
  the customer placed an order during that run.

## Unknowns

`SimConfig.unknown_policy` decides how an UNKNOWN filter result counts: `"pass"` (the default)
treats it as matching and `"fail"` as not matching. Running both gives an upper and a lower
bound. Every report states whether the result is exact and lists the features involved.

Damaged or unreadable input is handled the same way: reported, never guessed at. (Design choices.)

| Input | What happens |
|---|---|
| A flow whose trigger, flow filter, re-entry criteria or action list is unreadable, or whose steps form a loop | The flow is left out of the simulation; the others still run. |
| A step whose settings are unreadable (an unknown delay unit, a missing delay length, an unknown status...) | Runs stop at that step, because what follows it cannot be known. |
| A condition that is incomplete or cannot be evaluated (an invalid regular expression...), or membership of a list or segment that is not in the snapshot | UNKNOWN |
| A trigger metric, list or segment that is not in the snapshot | The flow never starts; the result is marked inexact. |
| A flow that keeps re-adding someone to the list or segment that triggers it | Cut after 50 entries in 24 hours. What Klaviyo does here has not been tested. |

The first two also appear as a WT001 finding. `windtunnel apply` refuses to write a flow that has
any unreadable part.

## Comparisons

`compare` and the MCP tool `simulate_change` replay the **same** synthetic customers and the
same events against the original and the changed account (common random numbers). Differences
are reported per seed, and a verdict such as "worse on every seed" appears only when every seed
agrees.

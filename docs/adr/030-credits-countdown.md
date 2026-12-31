# ADR-030: Credits countdown, sharper (PRD v2 CRD, stage 3b)

**Status:** Accepted and built: proposed 25 Dec 2026, merged in #220 on 25 Dec 2026 and live with no on/off setting (PRD v2 stage 3b, item 3b-4; AWS only: Google Cloud, Azure and DigitalOcean are 7a-4). This is an exception to the rule that a new customer-visible feature ships behind a setting that is off by default (as ADR-026's `guardrail_check` does); no switch was added, and the alert email is an optional email each admin can turn off (`credits_alert`, below).

## Context

PRD v2 CRD: "As a funded founder, I want to know exactly when my free credits run out and what my first real bill will be." Five acceptance criteria: build on the PRD v1 runway (AC1); AWS credits where the bill shows them (AC2); days left, the run-out date and the first full month's bill after credits, in the viewer's currency (AC3); from 90 days out, a "cut before the cliff" list in the weekly review (AC4); alerts at 90, 30 and 7 days to workspace admins (AC5).

PRD v1 US-2.4 already had a runway (`credits/service.py`): the burn is the average of the credits the bills applied over the last 30 days; an admin enters the balance from the AWS Billing console; remaining = balance less the credits applied since; the run-out date is that divided by the burn; the bill afterwards is the 30-day spend before credits. What it lacked: credits with different expiry dates, AWS's own rules for which credit is used first and how long a credit lasts, the first month's bill as a forecast, a list of cuts, and alerts.

What AWS says (all read 25 Dec 2026, sources below):

- The Billing console's Credits page lists each credit with its "Amount remaining" and its duration (to the expiry date). "AWS updates **Amount remaining** at the *end* of each billing cycle"; a credit's details also show an "Estimated amount remaining" for the current month, "updated daily" (only this per-credit estimate is daily: the estimate on the Bills page's Savings tab "is updated monthly"). Each credit's details also show its **Applicable products** (the services it can pay for) and its **Duration**, "from the date it takes effect to the date it expires". Credit statuses: Active, Paused (not applied until resumed), Exhausted, Expired.
- With several credits, AWS applies them in this order: the soonest expiry first, then the fewest eligible services, then the oldest. A credit is applied to the largest service charge first. The billing cycle starts on the 1st of each month.
- AWS Promotional Credit Terms §9: a credit redeemed "will be applied to offset eligible fees and charges incurred during the entire billing cycle in which it expires"; unused credit is forfeited, never refunded. §7: credits are not applied against taxes. §1: they do not pay for Marketplace, Ineligible AWS Support (Enterprise Support, Unified Operations, Enterprise On-Ramp, Resold Support and Partner-Led Support), Route 53 domain registration or the upfront fees of Savings Plans and Reserved Instances.
- CUR 2.0 `line_item_line_item_type`: `Credit` ("Any credits that AWS applied to your bill", and AWS may update reports after they are finalized) and `Refund` ("The negative charges that AWS refunded money for"). Cloudoptics maps both to the FOCUS charge category `Credit` (`ingestion/focus.py`; `Refund` also gets the charge class `Correction`), and `cost_daily` keeps the category, not the class.

## Decision

### 1. The balance: one total, or each credit with its expiry (AC1, AC2)

`PUT /costs/credits/balance` takes either `amountUsd` with its `expiresOn`, as before, or `credits`: 1 to 20 credits, each `amountUsd` and `expiresOn`, exactly as the Credits page lists them, and the date the amounts are as of (`asOf`, not in the future; no credit may expire before it). Amounts are kept to the cent (half to even). The credits go to `credit_balance.parts` (jsonb, migration 0083; its CHECK takes only objects with an amount and an expiry date); the total and the earliest expiry still go to `amount_usd` and `expires_on`, so the release before this one reads a sensible single figure during the deploy (expand only).

- **The expiry date is required** (422 without it, review 2). Every AWS credit has one (Duration), and v1's reading of a missing date as "never expires" failed open: it could show "Not at this rate" or stay quiet while a credit expired. A balance kept from v1 without an expiry is read as `expiryUnknown` (§3).
- **`asOf` defaults to the last day of last month**, in the API and the form (review 1): AWS updates "Amount remaining" at the end of each billing cycle, so it is "as of the last billing cycle". The form labels the field "Amounts as of" and the amount "Amount remaining (USD)", AWS's name, and says that "Estimated amount remaining" is today's figure, to date it today if the admin copies that one instead.
- **Paused and service-limited credits** (review 3, founder decision: warn, don't ask per credit). The form says to leave out Paused credits (AWS does not apply them until resumed) and that a credit limited to some services (its Applicable products) can make the date earlier: such a credit can only pay for those services, so the burn on it may be slower than the average and what is left of it can expire unused.

### 2. Burn and refunds (AC2)

Unchanged from v1: the average daily credits applied over the last 30 days of bills (fewer when the bills start later). Because a refund also arrives as the category `Credit` and `cost_daily` cannot tell it apart, a refund counts as credits used: the countdown errs early, never late. The same holds for a credit AWS applies to tax-free charges only: the bills are the truth of what was applied.

### 3. Run-out date and days left (AC3): `credits/runout.py`

Pure functions on `Decimal`, no database:

1. **Order:** soonest expiry date first (a v1 credit without one last); equal dates keep the order entered. AWS's next two rules, the fewest eligible services and then the oldest, use each credit's Applicable products and start date, which its details page does show; the form does not ask for them per credit (§1, founder decision), so equal expiry dates keep the order entered.
2. **Cover date:** an AWS credit covers charges up to the last day of its expiry month (Terms §9; the cycle starts on the 1st). With a non-AWS connection in the workspace the expiry date itself is used, until Phase 7 checks those clouds' rules.
3. **Replay** (`left_after`): each day after the balance date, the credits the bills applied come off the credits in that order; a credit past its cover date loses what is left of it; credits given back (a negative day: a refund, or AWS re-applying credits after a sharing change re-runs the month) return to the first credit still valid.
4. **Out of date** (`outdated`): if the bills applied more than every credit entered, by over USD 1 or 1% of the balance (more than rounding), new credits arrived since the balance was read, or it was entered too low. Status `balance_outdated`: no run-out date, a message to enter it again, no alerts.
5. **Run out** (`run_out`): from the latest day of bills (or the balance date if later), the burn carries on credit by credit. A credit whose cover date comes first stops there, and what is left of it **expires unused** (shown: AWS does not refund it); the next credit carries on. The run-out date is the **last day the credits fully cover**: a fraction of a day rounds down, so the date is never late. `expiresFirst` is true when the last credit used ends by expiring.
6. **Days left** count from **today**, not from the latest bills (bills lag a day or two; the date does not move, the days do). Status `ending_soon` at **90 days or fewer** (v1 said under 90; AC4 and AC5 say "from 90 days out").

Edge cases, each with a test (`test_crd_runout.py`, `test_crd.py`):

| Case | Decision |
|---|---|
| Expiry before burn | The earlier wins: the credit ends at its cover date; what is left expires unused. |
| Several credits | Used one after another in AWS's order; one can expire unused while a later one lasts. |
| Zero burn (under half a cent a day) | Nothing is used: they end when the last one expires (all of it unused). |
| No expiry date (a v1 balance) | `expiryUnknown`: the date is the latest it could be, shown "or earlier"; status `expiry_unknown` where it would have been `ok`; never "Not at this rate"; the Costs page says it could not check and the date may be earlier; an alert threshold never re-arms from it (§6). |
| Over ten years away | "Not at this rate" (no date). |
| Credits already gone | `used_up`, days left 0, the run-out date the day they ran out (or the cover date if they expired). |
| Credits added mid-period | Seen as more applied than entered (`balance_outdated`), as above. A balance entered in the same month as new credits is simply the new total. |
| Refunds, negative usage | A refund counts as used (§2); a day with credits given back returns them to the credit in use. |
| Partial months | The burn is per day; the cover date is the end of the expiry month; the first full month is the next whole calendar month (§4). |

### 4. The first full month's bill (AC3): `trends/forecast.py month_without_credits`

The first full month is the calendar month after the later of the run-out date and the latest bills: the first month with no credits at all. Its bill is the **Forecast page's months-ahead method** (`outlook`, refactored into `project` so both share it) run on the **spend before credits**: the same last 90 days of bills with each day's credits added back (`TrendDay.credits`, from the same query), the same bounded straight line (or the last 7 days' run rate under 28 days of bills), last month's once-a-month charges, and tax at its share of the spend before credits (Terms §7: the bills show tax on the whole spend). Its range widens 5% for each month ahead (at most 50%), as on the Forecast page. It is a future amount, so it is shown at **today's rate** in the reader's currency.

The runway no longer shows v1's "bill without credits" (the last 30 days' spend before credits) beside this forecast: one question, one figure (review 7).

It is not on the Overview: `GET /costs/credits/cliff` (viewers and up, ETag) carries it, and the Costs page asks for it. `GET /costs/credits` (on the Overview, inside the CI performance gate of ADR-028) gains only conversions and one `SELECT DISTINCT provider FROM cloud_connection`; its SQL on `cost_daily` is unchanged.

### 5. Cut before the cliff (AC4): `credits/cliff.py`

From 90 days before the run-out (status `ending_soon`), and not after the credits are gone, `cuts` lists the open recommendations (new, assigned, in progress; the primary of each overlapping group, so savings add up) with a saving above zero, **biggest monthly saving first** (USD, which orders them the same as at today's rate), at most five, with the Recommendations page's own figures, risk and effort: nothing new is estimated. `cutsTotal` and `billAfterCuts` (the first full month's bill less the cuts, never below zero) go with them. REV, the weekly review, is not built: until it is, the **weekly digest** carries a "Cut before the cliff" section from the same service, and the Costs page shows the list. REV reads `cliff.cuts`.

### 6. Alerts at 90, 30 and 7 days (AC5): `credits/alerts.py`

**State.** `credit_alert` (migration 0083, FORCE RLS, the app role may select, insert and update): one row per threshold per **episode**. Statuses: `unseen`, `armed`, then `baseline`, `covered`, `due`, `sending`, `sent`, `failed`, `gave_up` or `skipped`.

**Rules** (`decide`, pure):

- A **crossing** is an armed threshold whose days left are at or under it. One email per crossing, for the **tightest** threshold crossed: looser ones crossed with it are `covered` (the email names the days left). A looser email not out yet when a tighter one crosses is `skipped` (stale).
- **Re-arm:** a fired threshold becomes a new episode once the run-out moves back out past **1.5 times** the threshold (over 135, 45 or 10 days), or to "not at this rate", **and has stayed there for 24 hours** (`credit_alert.far_since`, review 9), without a gap: a look with no countdown (below) starts the day again (review round 2). So a burn that wobbles around a threshold does not email twice (a 60-day simulation with ±15% daily noise sends exactly 90, 30, 7), a balance typed wrong and corrected within the day sends nothing again, while new credits that push the date well out start the countdown again a day later. A runway with `expiryUnknown` never re-arms: its date is only the latest it could be (still `ending_soon` within 90 days, so it still alerts).
- **Before the feature:** 0083 seeds `unseen` rows for every workspace that already had a balance; at its first look a threshold already passed is `baseline`, never emailed. A workspace with no rows got its first balance after the release, so its first look counts (the admin who enters a balance 60 days out hears about the 90-day mark at once).
- Only a runway with a countdown is looked at: `ok`, `ending_soon` or `used_up` (0 days). No balance, a balance out of date, or a far date read from a balance without an expiry date (`expiry_unknown`), changes nothing; an email still owed then is dropped (`skipped`, "no countdown"), unless it is on hold because the date read far: that one keeps waiting and goes out if the date reads near again.

**Outbox.** `evaluate` applies the rules in one transaction and marks the crossing `due`. `deliver` claims due rows (and failed rows whose next try has come, and rows left `sending` over 30 minutes by a worker that died) in a second transaction, renders one email per currency (each admin's own; future amounts at today's rate, the basis and rate date in the footer, CUR AC5, AC7), with the exact amounts the app converts (`burn_exact`, `remaining_exact`, the forecast's `exact_amounts`), so each is rounded once, in the conversion, and the email shows the app's figures (review 4), then sends each admin's email **with no transaction open**, recording each in `notification` (`credits:<row>:<email>`, unique per workspace). An admin already recorded as sent is never sent again, so a retry sends only what is owed. Then the row is `sent`, or `failed` with the next try at 1, 2, 4 ... hours (at most a day), `gave_up` after 8 tries, or `skipped` with no admin. Postmark takes no idempotency key, so a worker dying between the send and its record can send that one email twice; never a whole alert.

**Jobs.** `credits.alerts_poll` runs hourly at :23 (`queueing_lock` `credits.poll`) and queues `credits.alerts` once per workspace with a live connection (`defer_once`, lock `credit-alerts:<tenant>`), queue `notifications`, no Procrastinate retry (the row carries the backoff).

**Who.** Admins (the PRD names them), through the notification preferences like every optional email (FR-NOT-02, 03, 06, review 5): a new kind `credits_alert` (0083 widens `notification_preference`'s CHECK), on by default, shown to admins under Settings, Email notifications, and `deliver` asks `preferences.recipients(session, tenant, "credits_alert", ("admin",))`, the one recipient rule. Each email ends with the way to turn it off, as the digest does. Should it become a critical email that cannot be turned off, that is one line (`OPTIONAL = False` in `credits/alerts.py`). There is no in-app inbox in the product; in the app, the Overview warns from 90 days with the date, and the Costs page shows the countdown, the first full month and the list.

### 7. Money (CUR)

Only AWS's credits count down (AC2): the credits applied are read with `provider = 'aws'`; another cloud's credits stay in its spend (review 8). Every amount the API sends is a `ShownMoney`: credits applied convert day by day at each day's rate (`appliedMonthShown`, `usedSinceBalanceShown`); what is left, the burn, what expires unused, the first full month's bill, its range and the cuts look ahead and convert at today's rate. The web only lays them out (`noRateMaths.test.ts`). The emails convert the same exact amounts as the API (`test_crd_ac5_the_email_shows_the_figures_the_app_shows`: a burn of USD 15.004 at NGN 1,550.25 is NGN 23,259.95 in both).

## Consequences

- An admin can enter credits as the console lists them; the countdown follows AWS's order and expiry rule, says what will expire unused, and says what the first month without credits will cost.
- The countdown is only as good as the balance. Credits arriving later show as `balance_outdated` until the balance is entered again; that is deliberate (AWS does not report the balance through an API Cloudoptics may read).
- Founders who already had a balance get no alert for a threshold passed before the release.
- The digest now runs the 90-day forecast once more per workspace a week.

## Alternatives

- **Count days from the latest bills (v1).** Rejected: a two-day lag would show "90 days" for two days.
- **Re-arm the moment days rise above the threshold.** Rejected: a daily burn that wobbles sends the same alert again and again.
- **One email row per admin per threshold as the state.** Rejected: the alert's state (crossed, covered, stale) is the workspace's, and the per-email ledger already exists (`notification`).
- **Read a credit without an expiry date as never expiring (v1).** Rejected: it fails open (review 2).
- **Ask each credit's Applicable products and start date.** Rejected for now (founder decision): the form warns instead; AWS's second and third ordering rules are left to the order entered.
- **Put the cliff in `/costs/credits`.** Rejected: it reads 90 days of bills and the recommendations, on the Overview's path.

## Founder decisions (open)

1. The AWS expiry-month rule (Terms §9) adds up to a month of cover to a credit that expires early in a month. It is AWS's published term; a stricter reading (the expiry date itself) is one flag (`whole_month`).
2. At-least-once on a crash mid-send (one email may go twice) rather than at-most-once (one may be lost).
3. The credits alert is an optional email, on by default for admins (decided in review 5, FR-NOT-02, 03, 06); making it critical is one line.
4. The expiry date is required for new AWS credits; a v1 balance without one shows "couldn't check" (decided in review 2).
5. Paused and service-limited credits: a warning on the form, no per-credit question (decided in review 3).

## Sources (read 25 Dec 2026, again for the review)

- AWS Billing User Guide, "How AWS applies credits" (the order with several credits, largest service charge first, the billing cycle begins on the first day of each month, a sharing change re-applies the month to date): https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/useconsolidatedbilling-credits.html
- AWS Billing User Guide, "View your credit balance and credit details" ("Amount remaining" updated at the end of each billing cycle; the estimate on the Bills page's Savings tab, updated monthly; Active and Paused): https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/credits-view-balance.html
- AWS Billing User Guide, "Credit details fields and statuses" (Amount remaining as of the last billing cycle, Estimated amount remaining for the current month updated daily, Applicable products, Duration from the date it takes effect to the date it expires, statuses Active, Paused, Exhausted, Expired): https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/credit-details-reference.html
- AWS Promotional Credit Terms and Conditions (§1 exclusions and "Ineligible AWS Support", §7 taxes, §9 the expiry billing cycle and forfeiture; last updated 24 Sep 2026): https://aws.amazon.com/awscredits/
- AWS Data Exports, CUR 2.0 line item columns (`line_item_line_item_type`: Credit, Refund): https://docs.aws.amazon.com/cur/latest/userguide/table-dictionary-cur2-line-item.html
- Postmark, Email API (one recipient per email here; `Tag`; no idempotency key): https://postmarkapp.com/developer/api/email-api

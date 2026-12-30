# ADR-032: Plans and billing (PRD v2 stage 4a): Stripe and Paystack in test mode, hosted checkout, a provider-read state machine, plan limits, off by default

**Status:** Proposed 25 Dec 2026 (PRD v2 stage 4a; built against each vendor's test mode with the setting off, founder rule of 24 Dec 2026). Prices are placeholders until the founder sets them (decision D1). Revised 25 Dec 2026 after the payments and security review of PR #228 (round 1): who a Paystack payment belongs to (section 5), plans of deleted workspaces (section 9), Paystack plan changes as outbox tasks (sections 5a and 6), checkout expiry and late payments (section 3), and the change preview (section 6). Revised 26 Dec 2026 after review round 2: a time budget for each outbox attempt and a change recorded once (sections 5a and 6), the change's start date kept at its first attempt and staff told when a failed change leaves the old plan ending (section 6), a Paystack payment matched on its card and its next payment date too (section 5), a change made as its workspace is deleted (section 9), and the staff address required with billing on (section 10). Revised again 26 Dec 2026 after review round 3: a failed last attempt of a Paystack change looks for the subscription it made before choosing its outcome, and takes it as the change or ends it (sections 5a and 6); a create Paystack commits after the change looked is found and ended when the change is recorded, by the sweep before the start date and by its own webhook (section 6, migration 0085's `checked_at` and `billing_change_for`); a payment's annual subscription may first charge 361 to 367 days after it (section 5).

## Context

PRD v2 §4a: "Final prices per spend band"; "Paystack (naira) and Stripe (USD, GBP)"; "Plan limits, upgrade and downgrade, invoices". Exit gate: "Paid sign-up works end to end in both payment methods."

PRD v2 §7 sets four plans (Free, Starter, Growth, Scale) and these rules: "spend bands use the 3-month average in USD; flat price per band, never a percentage of spend or savings; Paystack (NGN) or Stripe (USD, GBP); naira prices fixed 12 months on annual plans; going over a band never cuts features mid-month; design partners free during beta plus a launch discount."

The founder ruled on 24 Dec 2026 that anything needing an owner account or a price is built against the vendor's test mode with its setting off, with prices in configuration as obvious placeholders, never in logic, and that no vendor account is created, no real key used and no live endpoint called.

Money moves here, so the threats are fraud (a plan without paying, or at a lower price), a webhook forged or replayed, one workspace's payment landing on another, features cut from a customer who paid, and card data or keys leaking. Each decision below names the control.

## Decision

### 1. The catalogue: plans, bands and prices are configuration

`billing/catalogue.py` holds what does not change with prices: the four plans, their order, the features of each (PRD §7's table, cumulative), the provider per currency (NGN to Paystack, USD and GBP to Stripe) and the Free plan's one cloud account (`FREE_CLOUD_ACCOUNTS = 1`).

Everything priced is JSON: the setting `CLOUDOPTICS_BILLING_CATALOGUE_JSON`, or the shipped `billing/prices_placeholder.json` when it is empty. The JSON holds:

- the band ceilings in USD (Free under 2,500, Starter under 10,000, Growth under 50,000, Scale above; the Free figure is PRD §7's "about $2,500", the others are placeholders);
- the naira lock in months (12, PRD §7);
- one price per plan, currency and interval (month or year), as a decimal string in major units with the provider's own reference (a Stripe `price_...` id or a Paystack `PLN_...` plan code);
- optional partner prices (the launch discount, decision D2);
- optional `retired` prices: still recognised for customers already on them, never offered.

The shipped file says `"placeholder": true` and its amounts are 1.00, 2.00, 3.00 (USD and GBP) and 1,000.00, 2,000.00, 3,000.00 (NGN) a month, so nobody mistakes them for prices. Staging and production refuse to start with billing on while the catalogue is the placeholder (`Settings.billing_problems`, in the settings guard). `parse` is strict: unknown fields, a price with more digits than the currency's minor unit, a zero amount, bands out of order, two offers for the same plan, currency and interval, a reference used twice, or a partner price without a standard price are all refused at start-up.

A price is always flat per band and interval. Nothing in the code multiplies spend or savings by anything (PRD §7: "never a percentage").

### 2. Providers behind one interface (ADR-018's plug-in pattern)

`billing/providers/base.py` defines `PaymentProvider` (name, currencies, intervals, checkout hosts) with three parts: `webhooks` (verify, read), `checkout` (start, read, expire) and `subscriptions` (fetch, preview, change, cancel, resume, end). `billing/providers/registry.py` registers Stripe and Paystack lazily, as `providers/registry.py` does for clouds, and `for_currency` picks one. Routes and jobs never import a vendor module.

Both adapters speak HTTP through `providers/http.py`: the secret key goes only in the `Authorization` header, never in a URL, log or error. Answers over 1 MiB are refused while they stream: a declared length over the cap at once, and a body read in chunks no further than the cap, so a large answer is never held whole. Errors carry the HTTP status and Stripe's error `code`/`type` only, never a body, and say whether to retry (408, 409, 425, 429 and 5xx). Tests swap the transport for `httpx.MockTransport` fakes (`tests/fake_stripe.py`, `tests/fake_paystack.py`) that answer with the documented objects. No test or run calls a vendor.

**Stripe** (`providers/stripe.py`): every request sends `Stripe-Version: 2026-12-16.endive` (the current version, "Versioning", read 25 Dec 2026) and every POST an `Idempotency-Key` ("up to 255 characters long"; keys are removed "after they're at least 24 hours old"). Stripe saves the first answer to a key and returns it again for the same key, and refuses the same key with other parameters; it recommends V4 UUIDs, and a key on a GET or DELETE has no effect (Idempotent requests). So a key names one request: a checkout uses `checkout-<our checkout id>` (a retried request is the same session), a plan change `change-<its guard id>`, a preview `preview-<uuid4>`, and cancel and resume a new V4 UUID for each request (a key shared by a cancel and a later resume made the second a no-op that still showed the old state; review round 1, S6). GET and DELETE send none.

**Paystack** (`providers/paystack.py`): JSON bodies, amounts in kobo ("Amount should be in the subunit of the supported currency", Transaction API), references `co-<uuid>`. Paystack has no idempotency header; the reference is unique per transaction, so the same checkout cannot start twice.

Both refuse any object in live mode (Stripe `livemode: true`, Paystack `domain` other than `test`) and the settings accept only test keys (`sk_test_`/`rk_test_` for Stripe, `sk_test_` for Paystack). Going live is a later change after the founder's decisions.

### 3. Checkout is the vendor's hosted page (PCI DSS SAQ A)

A paid sign-up is a redirect to Stripe Checkout (`checkout.stripe.com`) or Paystack's checkout (`checkout.paystack.com`). Card details never reach Cloudoptics: no card field, no iframe and no vendor script on our pages. The PCI SSC's FAQ 1588 says a merchant whose site redirects the customer to a PCI DSS compliant third-party payment page stays eligible for SAQ A, and that the new SAQ A criterion about scripts applies to pages that embed the payment form in an iframe, not to a redirect. **Cloudoptics stays within SAQ A.** The web page only follows the URL the API returns; the API checks that the URL's host is the vendor's checkout host before returning it.

`POST /v1/tenants/{id}/billing/checkout` takes a plan, a currency and an interval. **The client never sends an amount**: any other field is refused with 422, not ignored (ASVS 5.0 2.2.1). The server picks the catalogue price (the partner price for a design partner), records a `billing_checkout` row with that price and amount, and asks the provider for a session:

- Stripe: `mode=subscription`, one line item at the catalogue `price`, `client_reference_id` and metadata set to our checkout id and workspace id (on the session and on `subscription_data`), `expires_at` 31 minutes ahead (Stripe takes 30 minutes to 24 hours after creation; one minute of margin), `subscription_data[billing_mode][type]=flexible` set explicitly rather than left to the account's default, success and cancel URLs built from the server's own `app_url` (no open redirect). No email is sent to Stripe.
- Paystack: Initialize Transaction with the admin's email (Paystack requires one), the amount in kobo as a string, `NGN`, our reference, the plan code and the callback URL.

The request holds no database connection while the provider answers (`db.release` and `db.resume`, 3a-HOLD). A workspace has at most one open checkout: a partial UNIQUE index on `billing_checkout (tenant_id) WHERE status IN ('starting', 'open')` and a row lock on the account make two requests at once start one session (ASVS 5.0 2.3.4). The same plan, currency and interval again gets the open session's URL back. A provider error marks the checkout failed, frees the slot and answers 502 `payment_provider_unavailable`, with nothing charged. **Expiry.** The checkout's expiry here is the provider's: a Stripe checkout stores the session's own `expires_at`, so the two agree. Paystack documents no expiry for an initialized transaction, so a Paystack checkout lapses here after 30 minutes (`CHECKOUT_TTL`). A lapsed checkout is marked expired by the write paths and by the sweep, never by a read (`GET .../billing` writes nothing), and its Stripe session is expired at Stripe through the outbox (section 5a; `POST /v1/checkout/sessions/{id}/expire`, which Stripe accepts only for an `open` session), so it can no longer be paid. **A late payment** (a Paystack transaction paid after its checkout lapsed, or a Stripe session paid just as it lapsed) is handled explicitly: with no plan live it is honoured and audited `billing.late_payment`; with another plan live it is a second subscription, ended at the provider and reported to staff (section 5a), who refund it.

Refusals (409): `deletion_scheduled`, `already_subscribed` (a plan is live, including one canceled with paid time left), `below_band` (the spend band needs a higher plan), `checkout_open` (another offer is open); 422 `no_price` when the catalogue has no price for the choice.

### 4. The billing state machine (`billing/state.py`)

A workspace's billing state is one of `free`, `trialing`, `active`, `past_due` or `canceled`. It is pure code with no database or clock. It changes only by applying a **fact**: the state of one provider subscription **as read from the provider's API** when the event is processed, stamped `as_of` with the time of that read. Webhook bodies are never facts. Because each fact is a fresh read, the newest read wins whatever order events arrive in (Stripe: "Stripe doesn't guarantee the delivery of events in the order that they're generated"), and the same fact twice changes nothing.

Guards, in order, each leaving the account unchanged with a reason:

1. `stale`: the fact was read before the newest fact applied.
2. `other_subscription`: a subscription the workspace is not bound to and that did not come from a checkout this workspace started. A workspace binds to a subscription only through its own checkout, so another workspace's subscription can never move it.
3. `incomplete`: a first payment not made yet binds nothing.
4. `second_subscription`: a new subscription while the bound one is still live (trialing, active, past due, or canceled or set to end with paid time left). Never two at once. A subscription that is over (its period ended) is never live, so a Paystack change binds the new subscription once the old one's period has ended, whichever of their events arrives first (review round 1, S3).

Provider statuses map as follows:

| Stripe status | Here | Why |
|---|---|---|
| `trialing`, `active`, `past_due`, `canceled` | the same | |
| `unpaid`, `paused` | `revoked`: canceled now | "Revoke access to your product when the subscription is `unpaid`" (Subscriptions overview); a paused one is not paid for |
| `incomplete` | `incomplete`: nothing binds | the first payment is still due |
| `incomplete_expired` | `ended`: free | it never started |

| Paystack status | Here | Why (Subscriptions page) |
|---|---|---|
| `active` | `active` | |
| `non-renewing` | `active`, cancels at the period end | "currently active, but we won't be charging it on the next payment date" |
| `attention` | `past_due` | "still active, but there was an issue while trying to charge the customer's card" |
| `completed`, `cancelled` | `canceled` | |

An unknown status is refused (fail closed) and the event is marked failed.

**Features are never cut mid-period** (PRD §7). `past_due` keeps the plan for a grace period counted from when the provider says the payment failed (Stripe: the start of the period whose invoice is unpaid; Paystack `attention`: its most recent invoice), else from the first past-due read: 14 days by default, the setting `billing_past_due_grace_days` (1 to 60; decision D5; Paystack does not retry: "Subscriptions aren't retried"). Plan changes are refused while past due (409 `past_due`): a change could credit time that was never paid. `canceled` keeps the plan until `period_end`, then `settle` makes the account free while keeping the binding, so a late payment on the same subscription still restores it. A downgrade keeps the higher plan (`kept_plan`) until the end of the period paid at its price. Non-payment (`revoked`) and `ended` take effect at once: they are not "going over a band". A canceled Paystack subscription that carries no next payment date keeps the period end already known.

`effective_plan(account, now, grace)` gives the plan whose features apply now; a design partner gets Scale (section 7).

Tests (`tests/test_billing_state.py`) run every provider status from every state, every order and duplication of a whole lifecycle (each permutation ends where the in-order run ends), and each guard.

### 5. Webhooks

`POST /v1/billing/webhooks/{stripe|paystack}` (served under `/api` on staging and production). In order:

1. **The flag**: off, 404 before anything is read.
2. **Source address**: only the vendor's published addresses (`billing_webhook_check_ip`, on by default). The lists are settings, so a vendor's announced change needs no release: `billing_stripe_webhook_ips` (default Stripe's 15 webhook IPs, "IP addresses") and `billing_paystack_webhook_ips` (default 52.31.139.75, 52.49.173.169 and 52.214.14.220, Paystack "Webhooks"); each must be a non-empty list of valid addresses. The client address comes from the platform's trusted header (`client_ip`). Others get 403, logged with the address, so a missed change to a list shows at once. This is defence in depth; the signature is the control.
3. **Size**: over 256 KB is refused (413): a declared length at once, and a body sent without one is read in chunks and no further than the cap.
4. **Signature on the raw body**, before any JSON parsing or database work (`billing/signatures.py`), compared with `hmac.compare_digest` against every candidate (no early exit; ASVS 5.0 11.2.4):
   - Stripe: `Stripe-Signature` holds `t` and one or more `v1`; `v0` and other entries are ignored. The expected `v1` is the hex HMAC-SHA256 of `"{t}.{body}"` keyed with the endpoint's `whsec_` secret. Any `v1` may match (several during secret rolling). Only after a match is `t` checked: more than 300 s from the server's clock either way is refused. The tolerance can never be 0 (Stripe: "Don't use a tolerance value of 0"). A failure answers 400.
   - Paystack: `Paystack-Signature: t=...,v1=whk_<key id>:<hex>` (one or two `v1` during a rotation); the expected value is the hex HMAC-SHA512 of `t + "." + body` keyed with the whole `whsec_` signing secret, and `t` must be within 300 s either way. A failure answers 401, as Paystack's page shows. Until the account has a signing secret Paystack sends only the legacy `x-paystack-signature` (HMAC-SHA512 of the body keyed with the secret key, no timestamp). It is checked **only when no signing secret is configured**, so the timestamped check can never be downgraded to the legacy one.
5. **Replay and duplicates**: the event is stored in `billing_event` under the primary key (provider, dedup key) with `ON CONFLICT DO NOTHING`. The key is Stripe's event id; Paystack events carry no id, so it is the SHA-256 of the body. A replayed or duplicated delivery is answered 200 and not processed again. With the timestamp tolerance this stops replays for both vendors. Only the event type and the reference of the object to read are stored, never the body.
6. **Answer at once**: 200 `{"received": true}`. Event types we do not use are stored as `ignored` and never read. The rest is the job's (`billing/jobs.py`, task `billing.process_event` on the `billing` queue, one at a time per provider; inline in tests).

The job claims the event (`attempts + 1`, at most 8), then **reads the object from the provider's API with no database connection held**:

- Stripe: `GET /v1/events/{id}` (the event as Stripe has it, so a forged id that passed the signature is still unknown to Stripe), then the checkout session (and its invoice), subscription or invoice it names.
- Paystack: `charge.success` for one of our checkouts (reference `co-<uuid>`) is checked with Verify Transaction (`GET /transaction/verify/{reference}`): "Verify a transaction ... from your server using your transaction reference". Any other charge (a renewal) is not read further: it arrives as the subscription's `invoice.update`. `subscription.*` and `invoice.*` fetch the subscription.

**Who a Paystack payment belongs to** (review round 1, B1). Paystack keeps one customer per email, so an admin paying for two workspaces is one customer with two subscriptions, and Paystack creates the subscription after the charge. A Paystack subscription is therefore bound only through our own checkout: the verified charge lists the payer's live subscriptions created at or after the payment (List Subscriptions by customer, `perPage` 50, at most 4 pages), and the checkout binds the first on its own plan code that no other workspace holds. Since review round 2 (4(a)) a candidate must also charge the card the payment was made with (the transaction's `authorization.authorization_code`; Create Subscription takes an `authorization`, else "the customer's most recent authorization") and must next charge about one billing period after the payment: Paystack bills a monthly plan "on the same day, every month", and one "created on or between the 29th - 31st ... on the 28th of every subsequent month" (Subscriptions, read 26 Dec 2026), so 28 to 31 days later, with a day's margin either side for the time of day: 27 to 32 days. A year is not documented: 365 or 366 days, or as few as 362 if the monthly 28th rule applies to a year too, less a day for the time of day read in Lagos: 361 to 367 days (`NEXT_PAYMENT`; review round 3, F3, checked against every payment time from 2027 to 2029; the owner confirms annual dates in test mode, owner action 7). Binding still needs the same card and the same plan. A subscription made with a start date (as a plan change makes one) is therefore never taken by a payment. A payment for a deleted workspace ends only a subscription on the plan it paid for (the transaction's `plan_object`), never another workspace's on another plan. Until that subscription exists the event waits (`awaiting_subscription`, retried by the sweep). The customer is never used to find a Paystack workspace (`billing_owner` asks by customer for Stripe only, where a customer belongs to one workspace: a partial UNIQUE index), so a renewal or cancel of one workspace's plan never touches the other's.

Every price in a reading must be the catalogue's: a Stripe price whose `unit_amount`, currency or interval differ, or a Paystack plan whose `amount`, currency or interval differ, is refused (`RefusedReadingError`; the event is marked failed and nothing changes). A Stripe subscription with more than one item, or a quantity other than 1, is refused. A paid checkout whose amount or currency differ from the row the server wrote is refused and audited `billing.amount_mismatch`. **Amounts and plans in webhook bodies are never used.**

Applying the reading runs in one transaction. `billing_owner(provider, kind, ref)` (SECURITY DEFINER, fixed `search_path`, executable only by the app role) returns the workspace a checkout, session, subscription or customer belongs to; with no owner yet (Stripe may send `customer.subscription.created` before `checkout.session.completed`), the event stays pending and the sweep retries it. The job then scopes the session to that workspace (RLS), locks its account row and applies the facts. A provider error that may pass is retried; a refused reading is failed and staff are told (`event_refused`). An event still not applied after its last attempt is failed and staff are told (`event_failed`, with the event type and id, never the body). A periodic sweep (every 5 minutes, only with billing on) re-queues pending events older than 2 minutes, forgets closed ones after 30 days, lapses checkouts past their expiry, applies Paystack plan changes whose start date has passed (section 6) and runs the outbox (section 5a).

A paid checkout whose amount or currency differ from the row, a subscription at another price than its checkout's, and a second subscription for a workspace that has a live plan are refused **and ended at the provider** through the outbox, and staff are told, since money was taken (`amount_mismatch`, `price_mismatch`, `second_subscription`).

### 5a. The outbox: provider calls after the commit, and staff alerts

A provider call that follows a change here is written as a `billing_task` row in the same transaction as the change and made after the commit, with no database connection held, by the request or job that wrote it, else by the sweep (`billing/outbox.py`; ADR-029 §8, "vendor side effects after the local commit"). A rolled-back change calls nothing, and a failed call is not lost. Kinds: `end_subscription` (Stripe `DELETE /v1/subscriptions/{id}`, which cancels at once; Paystack Disable Subscription), `expire_checkout` (a lapsed Stripe session), `change_plan` (a Paystack plan change, section 6) and `alert`. One pending row per call (a partial UNIQUE index), a 5-minute lease on each claim and a 4-minute time budget for each attempt (`BUDGET`, under the lease, so an attempt is over before another runner may claim the call; an attempt out of time is a failed attempt, retried, and a Paystack change's retry reuses the subscription the attempt made; review round 2, R1), a retry after 2 minutes for an error worth retrying, at most 8 attempts; a call that cannot be made, or whose runner stopped on its last attempt, is closed as failed and staff are told (`task_failed`). A Paystack change is the exception: it is closed as its last attempt would have been (section 6), which tells staff what to do if anything, and `task_failed` does not follow, as it says to make the call by hand and a change made by hand could charge twice (review round 3, F1). If closing it fails too, staff get `change_unknown` (check both subscriptions), never `task_failed` (review round 4). The sweep also looks for strays of Paystack changes before they start (section 6). With billing off nothing runs: the rows wait until it is on.

**Staff alerts** use the platform's existing path: an email to `platform_admin_emails` (tag `billing_alert`) and a warning in the log. An alert says what happened, the provider and its references, and what to do; never personal data, an amount or a provider's message.

### 6. Upgrade, downgrade, cancel

Routes (admin only): `POST .../billing/change/preview`, `.../change`, `.../cancel`, `.../resume`, and `.../checkout/{id}/refresh` (the success page reads the checkout at once rather than waiting for the webhook). Each write audits the request (`billing.plan_change_requested`, `billing.cancel_requested`, `billing.resume_requested`), then calls the provider without a database connection held, then applies what the provider then holds through the same state machine.

**The preview** (WCAG 2.2 SC 3.3.4, "Error Prevention (Legal, Financial, Data)": a financial submission is reviewed before it is made). The web shows what a change will do and asks for a confirmation. A Stripe upgrade: Stripe's own invoice preview (`POST /v1/invoices/create_preview` with the subscription, its item at the new price, `proration_behavior=always_invoice` and a `proration_date`); the amount charged now is the sum of the lines whose `parent.subscription_item_details.proration` is true. The change is then sent with the same `proration_date`, so the charge is the amount shown; a proration date older than an hour, or ahead of the server's clock, is refused (409 `preview_expired`: preview again). A downgrade, or any Paystack change: nothing is charged now, and the preview says the new price starts at the period end.

- **Stripe** ("Change the price of existing subscriptions", "Prorations"): an upgrade updates the subscription item's price with `proration_behavior=always_invoice`, `payment_behavior=pending_if_incomplete` and the previewed `proration_date`, so the difference is invoiced now and the change only happens if it is paid. A downgrade uses `proration_behavior=none`: no credit, and the higher plan is kept to the period end (section 4). Cancel and resume set `cancel_at_period_end`, each with its own key, and the subscription is then read again: the page shows what Stripe holds.
- **Paystack** ("Subscriptions": a start date is for "when you want to switch a customer to a different plan"): the request records the change (its guard row, `starting`, with no expiry) and queues a `change_plan` task (section 5a); the page shows `changePending`, and a second change, a cancel or a resume is refused meanwhile (409 `change_pending`). The task disables the current subscription first (decision D6, still open: the customer is never charged twice), then reuses a subscription on the new plan with the same start date created since the change began (a retry after a lost answer), else creates one with `start_date` set to the old one's `next_payment_date`, read once at the first attempt, while the old one still renews, and kept on the change record (`starts_at`), so a retry never reads it from a subscription already disabled (review round 2, R2). No answer: tried again later, the old subscription left disabled. Refused, or the last attempt: the old subscription is enabled again, and before the outcome is chosen the old subscription is read again and the new one looked for (Fetch Customer for the customer's integer id, then List Subscriptions with the reuse rules above: the new plan, a start within a minute of the kept date, created since the change began; review round 3, F1). A new one found while the old one, read, no longer renews is the change, made after all: it is recorded as scheduled and audited `billing.plan_change_adopted_late`, and staff are not told. A new one found while the old one renews again (read so, or its enable confirmed) is ended and audited `billing.plan_change_duplicate_ended`. With none found the change is failed and audited (`billing.plan_change_failed`, with its outcome): `change_undone` when the old one was enabled again, `change_not_made` when it never stopped renewing, and `change_not_undone` when it is not known to renew (enabling failed or was never tried, or the read failed): staff are told to enable it, which cannot charge twice as no new one exists, and the page shows the plan set to end. When the look gets no answer, or a new one is found beside an old one that cannot be read, the outcome is `change_unknown`: staff are told to check both subscriptions and keep exactly one that will charge, never to enable the old one (docs/11g RB-26). A task that runs out of attempts, or out of time on its last attempt (cut off, perhaps, after Paystack made the new subscription), does the same. The change is recorded once: the record moves from `starting` to `scheduled` only if it is still `starting`, so a second run of the same change (one past its lease) ends the subscription it made, audited `billing.plan_change_duplicate_ended` (review round 2, R1).

  **Strays** (review round 3, F2). Paystack may commit a create after the change looked for it (an attempt cut off while its create was in flight, or a create answered with an error and made later). The stray is found with the same rules and ended, audited `billing.plan_change_duplicate_ended`, never one a workspace holds, in three places. (a) When the change is recorded, it looks again and ends all but the recorded one. (b) The sweep looks again an hour after the change was recorded or failed, when the outbox has long finished with it (8 attempts, 2 minutes apart, under a 5-minute lease each: under an hour), and again in the hour before the start date, as every stray first charges at the start date; `checked_at` keeps when it last looked, and a look with no answer is tried at the next sweep. (c) The stray's own webhook: `subscription.create` ("A subscription has been created", read 26 Dec 2026; as for every event the subscription is read from the API, not the body) names a subscription no workspace holds, and `billing_change_for` matches it to a change: the workspace's customer, the change's plan, a start within a minute of the change's, created since the change began, and exactly one such change. A recorded change keeps its own subscription and the stray is ended; a failed change's stray is ended while the workspace's plan renews, and if that plan will end, staff are told to check both (`change_unknown`). A change still being made leaves the event to be tried again.

  **The same renewal day** (review round 4). Paystack charges every subscription at one fixed time of day, not at the time it was bought: Fetch Subscription's example was created at `2016-03-30T00:01:04.000Z` and next charges at `2016-04-28T07:00:00.000Z` (`cron_expression` `0 0 28 * *`), and List Subscriptions' was created at `2016-10-01T10:59:59.000Z` and next charges at `2016-10-15T00:00:00.000Z` (Subscription API, read 30 Dec 2026). So "a start within a minute of the change's" means "due on the same renewal day", and the rules above reach every subscription of one payer due that day on that plan, including another workspace's. The test fake charges at 07:00 UTC, as the examples do. Three rules keep the matching to the change's own:
  - **A payment comes first** (P5). A subscription a payment may still bind (`billing_payment_pending`: a checkout on its plan, open, so its payer is not known yet, or paid by its customer, with no subscription yet and started before it was made) is never a stray, on any path: its webhook leaves the event to be tried again, and the sweep leaves it and looks again at the next sweep (`checked_at` is not set). Paystack makes a paid checkout's subscription after the charge, so its `subscription.create` may come before the charge that binds it. An open checkout lapses after 30 minutes, after which the subscription is judged by the rules above.
  - **Never another workspace's** (P6). A change never reuses or adopts a subscription another workspace holds, or one a payment may still bind: a retry passes it over (Paystack's `change` takes the refs to pass over) and makes its own; after three passed over it tries again later. The last attempt's look leaves such a one out before choosing its outcome. Whether a payment may still bind a reused one is read from the look that follows the reuse (List Subscriptions, after Fetch Customer). When that look gets no answer, the answer is unknown, never "no" (review round 5, R5-a): the attempt makes nothing and is tried again 2 minutes later, and on the last attempt the look before the outcome decides (no answer then: `change_unknown`). Trying again was chosen over passing the reused one over at once. Passing over would make a second subscription while the reused one may be this change's own (a create whose answer was lost), and the sweep would then have to find and end it before the start date. A reused one that an answered look does not list is passed over.
  - **Two alike act on neither.** A stray is not ended when another change is like it (`billing_change_for` returns at most two rows), on every path (a), (b) and (c); the webhook (c) acts only when exactly one change, this one, is. One payer's two changes to the same plan due on the same renewal day are alike, so a subscription either could have made is left alone: its event is tried again and finally reported to staff (`event_failed`), who end it in the Paystack dashboard ([docs/11g RB-26](../11g_runbooks_and_operational_readiness.md)). A change whose workspace was deleted while its calls were made has no record left, so no change is like what it found: each is its own, tombstoned and ended (review round 5, R5-b; round 4 had left them). A workspace's own earlier failed change of the same plan and day is alike too, and is reported the same way.

  Remaining risk, reported: (a) and (b) never end a subscription a workspace holds or a payment may still bind. An open checkout on the same plan, whoever its payer, defers ending a stray on that plan until it is paid or lapses (30 minutes, then the 5-minute sweep: about 35 minutes at most); the sweep ends it afterwards, and its event may meanwhile be given up and reported (`event_failed`). Two edges: a **paid** checkout whose subscription never arrives defers the stray without limit (that payment's own `charge.success` is given up and reported, `event_failed`, so it is not silent); and a deferral still running at the start date lets the stray charge once, as the sweep stops looking at the start date (staff end it and refund, RB-26). The owner confirms the fixed charge time in test mode (owner action 7). Done: the change is scheduled for the next payment date, with no proration (D6), the checkout row is `scheduled` and the API shows `scheduledChange`; resume is refused (409 `change_scheduled`). At the start date the new subscription binds once the old one's period is over, whatever order the events come in (section 4), and the sweep reads and applies any change whose start date has passed, so a missed event cannot leave the workspace on Free while the new plan charges. Cancel is Disable and resume is Enable, each followed by a fetch.

Refusals: `not_subscribed`, `deletion_scheduled` (change, preview and resume), `past_due`, `canceling`, `same_plan`, `below_band`, `change_scheduled`, `change_pending`, `preview_expired`, `no_price`, `checkout_open`. The plan list says, per plan, why it cannot be chosen (`unavailable`: `current`, `deleting`, `past_due`, `ending`, `change_scheduled`, `change_pending`, `below_band`, `no_price`), so the web offers no button the API refuses.

**Every plan change is audited.** `billing.plan_changed` is written, with the plan, status, period end and kept plan before and after, only when what the customer has actually changes. A newer read of the same state (only `as_of` moved) writes nothing. Checkout start, amount mismatches, duplicate subscriptions and each request above are audited too.

### 7. Plan limits, the spend band and design partners

**Free includes one cloud account** (PRD §7). With billing on, `service.require_cloud_account_room` runs where a connection is created: AWS `create_connection` (a reconnect too), the AWS connect intent, the AWS stack callback, and the Google Cloud, Azure and DigitalOcean create paths (those three are Phase 7 and hidden, but their routes exist). A transaction-level advisory lock per workspace makes two requests at once count one after the other. A Free workspace with one live connection gets 403 `plan_limit` with plain words. **Nothing already connected is ever disconnected**, and with billing off nothing changes.

**The spend band** is the average of the last three full months of AWS cost (`cost_daily.effective_cost_usd`, charge categories Usage and Purchase), over the months that have data, rounded once half-even to cents. Going over a band **never cuts anything**: the page shows a notice with `appliesFrom` (the end of the period paid for, or the first of next month), and checkout or change to a plan below the band is refused (409 `below_band`). Whether a band change moves the customer automatically at the next cycle is decision D4; until then it is notice-only.

**Design partners** (PRD §7: "free during beta plus a launch discount"): `billing_design_partners` lists workspace ids, with an optional end date `billing_design_partner_until` (decision D3). A listed workspace has Scale's features without paying, and its checkout uses the partner price where one is set.

**Naira price lock**: the first NGN annual subscription records `price_locked_until` (12 months, from the catalogue). Paystack charges the plan's amount at each renewal, so the lock holds as long as the plan code is unchanged; a retired price stays recognised for those customers. The date is shown only: nothing here re-prices a renewal (the default assumed until the founder's prices, D1).

### 8. Money

Amounts are integers in the payer's currency's ISO 4217 minor unit (cents, pence, kobo) everywhere in the API and the database, and decimal strings in major units only where shown (`amount_text`). The CUR rule holds: the API rounds once, half-even, to the minor unit (`catalogue.money` for the band average; prices are exact by construction, and `to_minor` refuses digits beyond the minor unit rather than rounding). The web formats only. No floating point.

### 9. Data, isolation and deletion (migration 0085)

- `billing_account`: one row per workspace that has started a checkout (state, provider references, the Stripe item or Paystack email token, the price). No card data, names or emails. FORCE RLS; deleted with the workspace (`privacy/deletion.py` TABLES).
- `billing_checkout`: each checkout and scheduled Paystack change (catalogue price, amount, status, provider references). FORCE RLS; deleted with the workspace.
- `billing_invoice`: invoices and payments read from the provider (minor units, status, dates, references; no hosted links, names or emails). FORCE RLS, no DELETE grant to the app role, and **kept** when the workspace is deleted (KEPT, for tax and accounting records), so it has no foreign key to `tenant`.
- `billing_event`: the shared webhook inbox (no workspace data).
- `billing_task`: the shared outbox (section 5a): a kind, a provider object reference, a reason and an outcome; no workspace id or personal data.
- `billing_tombstone`: a deleted workspace's provider references (subscription, checkout and session) and the deletion id; no workspace id or personal data. Kept, so a later payment or renewal is recognised.
- `billing_owner`: the lookup in section 5. The schema owner on the managed cluster is not a superuser and FORCE RLS binds it, so two SELECT policies for the owner let the function see every account and checkout. Its result is a workspace id only.
- `billing_change_for` (review round 3, F2(c)): the changes a subscription no workspace holds may be a stray of (section 6). SECURITY DEFINER like `billing_owner`, with a fixed `search_path` and no EXECUTE for PUBLIC; it returns a workspace id and a change id, at most two rows. `billing_payment_pending` (review round 4, P5): whether a payment could still bind a Paystack subscription (section 6), the same kind of definer; it returns true or false only. `billing_checkout.checked_at` keeps when the sweep last looked for a change's strays.

**Deleting a workspace with a plan** (review round 1, B2). With billing on, a workspace with a live paid subscription cannot be scheduled for deletion (409 `paid_plan_active`: cancel first). With billing off that check is skipped (it would send the admin to a page that answers 404, and must not block erasure). Once deletion is scheduled, resume, change and preview are refused (409 `deletion_scheduled`). The deletion job, before it erases the billing rows, queues the end of every subscription the workspace has at a provider (its plan and any scheduled Paystack change) and the expiry of its open Stripe sessions (section 5a), and keeps a tombstone of those references. A later event naming one (a Paystack checkout paid after the deletion, a renewal) ends the subscription and tells staff (`deleted_workspace`), who refund it; an invoice paid before the deletion is not reported. A Paystack change being made as its workspace is deleted finds its record gone: the subscription it made, and any other it made that its look finds (a create Paystack committed late), are tombstoned and ended (review round 2, 4(b); round 5, R5-b). With billing off the calls wait until it is on. Expand only; the down migration drops the six tables and the three functions.

The legal pages' facts (ADR-025, `apps/site/src/data/legal.json`) follow the code: `api.stripe.com` and `api.paystack.co` are classified as "Stripe and Paystack (not switched on)", and `billing_invoice` is in the tables a workspace deletion keeps, which the privacy notice's retention table states.

### 10. Settings and secrets

`billing_enabled` (off), `billing_catalogue_json`, `billing_stripe_secret_key`, `billing_stripe_webhook_secret`, `billing_paystack_secret_key`, `billing_paystack_webhook_secret`, `billing_webhook_check_ip` (on), `billing_design_partners`, `billing_design_partner_until`. The four secrets are `SecretStr`, read from the environment only, never logged or returned. Webhook secrets are separate from API keys and must start with `whsec_`; API keys must be test keys. Settings use `hide_input_in_errors`, so a refused value is never echoed in an error. In staging and production, the settings guard refuses to start with billing on if a secret is missing, the catalogue is the placeholder, or `CLOUDOPTICS_PLATFORM_ADMIN_EMAILS` is empty: every billing safety net ends in an email to staff there (review round 2, R3). They are not in `infra/digitalocean/provision.py`: the owner sets them when turning billing on (owner actions).

### 11. Off by default

With `billing_enabled` off, every billing route answers 404 from a router dependency, the limit checks return at once, the sweep does nothing and no provider is called (tested by counting fake-provider requests). The webhooks answer 404 before anything is read. The workspace routes check the caller first, as every workspace route does, so the API-wide checks hold for them too: no sign-in is 401, a connect-invite session is refused (`test_connect_invites.py`), and a support session's write is 403 `support_read_only` (`test_support_access.py`). The webhook route is listed among the public routes, proven by its signature. The workspace read (`GET /v1/tenants/{id}`) carries `billing` (true only while it is on), so the web shows the Settings page to admins only then.

### 12. The web page

Settings → Plan and billing (`/settings/billing`), admins only, behind the same setting, in its own lazy chunk (`area-billing`). It sends the plan, currency and interval, never an amount, and goes only to `https://checkout.stripe.com` or `https://checkout.paystack.com`. It formats the API's decimal strings and does no arithmetic on money. Back from the hosted page it reads the checkout once. A plan change is confirmed in a second step that shows the server's preview (section 6): the amount charged now for a Stripe upgrade, or what changes and when for a downgrade or a Paystack change (WCAG 2.2 SC 3.3.4). A plan the API would refuse shows why instead of a button (`unavailable`), and the monthly and yearly choice is a radio group with a `fieldset` and `legend` (WCAG technique H71). The demo has billing off.

## Threat model (STRIDE)

| Threat | Where | Control |
|---|---|---|
| **S**poofing: a forged webhook | webhooks | HMAC signature on the raw body, constant time, Stripe `v1` only; Paystack timestamped signature with no downgrade to legacy; published IPs; Stripe event re-read by id from Stripe |
| Spoofing: a member or viewer changes the plan | routes | `AdminAccess` on every route; tested per role |
| **T**ampering: a body names another amount or plan | webhooks, job | Bodies never used; every fact is a provider read; prices must match the catalogue in amount, currency and interval; checkout amount and currency must match the row the server wrote |
| Tampering: the client names an amount | checkout | Unknown fields refused; the server picks the price |
| Tampering: a price or plan edited in the vendor dashboard | job | Refused (`RefusedReadingError`): not the catalogue's amount or interval |
| **R**epudiation: who changed the plan, and when | all | Audit: checkout started, change, cancel and resume requested, `billing.plan_changed` (before and after), change scheduled or failed, late payment, amount and price mismatch, duplicate subscription |
| **I**nformation disclosure: card data | checkout | Hosted pages only (SAQ A); no card data touches Cloudoptics |
| Information disclosure: keys and secrets | settings, HTTP | `SecretStr`, env only, never logged or returned; `Authorization` header only; errors carry status and code only; validation errors hide input |
| Information disclosure: another workspace's billing | data | FORCE RLS on the three tables; `billing_owner` and `billing_change_for` return ids only; cross-tenant tests |
| **D**enial of service: a webhook flood or huge bodies | webhooks | 256 KB cap, signature first, IP allow-list, dedup; processing is queued and capped at 8 attempts |
| Denial of service: a slow provider holds database connections | routes, job | No connection held during provider calls (3a-HOLD); timeouts; 1 MiB answer cap |
| **E**levation of privilege: one workspace's payment moves another | job | A subscription binds only through the workspace's own checkout (`other_subscription`); a Paystack payment binds only a subscription on its plan created after it that no other workspace holds, and a Paystack customer never identifies a workspace; UNIQUE provider references per workspace; owner lookup by our checkout id; a reading for another workspace from a request is refused |
| Elevation: a plan that outlives its workspace | deletion job | The deletion ends every subscription at the provider (outbox) before erasing the rows and keeps a tombstone of the references; resume and change refused while deletion is scheduled; a later payment is ended and staff told |
| Elevation: a paid plan without paying | state machine | `incomplete` binds nothing; Stripe upgrades only if paid (`pending_if_incomplete`); Paystack payments verified; past due ends after the grace period; `unpaid` revokes at once |
| Elevation: two subscriptions, or a plan below the band | routes, state | One open checkout per workspace (unique index and lock); `second_subscription`; `below_band` |
| Replay of a valid webhook | webhooks | Timestamp tolerance of 300 s (both vendors) and the primary key on the event id or body hash |

## OWASP ASVS 5.0 (chapters V2, V11, V13, V15, V16)

- 2.2.1 to 2.2.3 (input validation, server-side, consistent): every request field is typed; provider answers are validated field by field before use.
- 2.3.1 to 2.3.5 (business logic): steps in order (checkout, then a paid read, then the plan); limits enforced server-side; one open checkout and one subscription (2.3.4 concurrency); high-value actions are admin-only and audited.
- 2.4.1 (anti-automation): webhooks capped in size and attempts; checkouts one at a time per workspace.
- 11.2.4 (constant-time comparison): `hmac.compare_digest` on every candidate.
- 13.3.x (secret management): secrets from the environment, separate per use, never logged; test keys only.
- 15.4.2 (concurrency): row locks on the account, advisory lock on the limit, the unique index on open checkouts.
- 16.2.5, 16.3.2, 16.3.3 (logging): no secrets, signatures or bodies in logs; refused signatures and limit hits are logged with a reason; business events are audited.

## Consequences

- Turning billing on needs only settings (owner actions), the founder's prices (D1) and a fresh review: no code change. Live keys need a code change (the test-key check), on purpose.
- Whether Stripe and Paystack are listed as sub-processors or as acting for themselves depends on founder decision D8 (legal review) and must be settled on the legal pages (ADR-025) before billing is on. Either way Paystack receives the paying admin's email; Stripe receives none from us (the customer types theirs on Stripe's page).
- Invoices are kept after workspace deletion. The privacy notice must say so.
- The web page (PR 2) lives under Settings, admin only, behind the flag.

## Alternatives considered

- **Stripe Elements or Paystack Popup/inline on our page.** More control over the look, but an iframe or vendor script on our page brings the SAQ A script criteria into scope. Rejected for now.
- **Trusting webhook bodies.** Fewer calls, but a forged or stale body could move a plan. Rejected: every fact is read from the provider.
- **Stripe Customer Portal for plan changes.** Less code, but plan changes would bypass the band and limit checks and the audit. Kept for later (for example, card updates).
- **Prices in code.** Rejected by the founder's rule.

## Founder decisions (open)

- **D1** Prices per band (Starter, Growth, Scale; monthly and annual; USD, GBP and NGN) and the band ceilings for Starter and Growth. Placeholders until set.
- **D2** Size of the design partners' launch discount (the partner prices).
- **D3** Whether design partners' free period has an end date (`billing_design_partner_until`), and which date.
- **D4** Over a band: notice only (built), or move the customer to the band's plan automatically at the next cycle.
- **D5** Past-due grace period: 14 days built, now the setting `billing_past_due_grace_days` (1 to 60), counted from when the provider says the payment failed.
- **D6** (still open) Paystack plan changes take effect at the next payment date with no proration (built), or a one-off charge for the difference; and the order of the calls: built as disable first, so the customer is never charged twice, with the old subscription enabled again if the new one cannot be created and staff told if that fails too. The other order (create first) risks two charges and is not built.
- **D7** Whether an AWS Organization (management account with members) counts as one cloud account on Free. Built as the default: the limit counts connections, so an Organization connected once is one.
- **D8** For the legal review of the ADR-025 pages, before payments go live: whether Stripe and Paystack act as sub-processors or for themselves (Paystack receives the payer's email; both take card details on their own pages), and how long invoice records are kept after a workspace is deleted. Built as the default: invoices kept, no purge. Also (review round 2): deleting a workspace ends its subscriptions, but the customer records at Stripe and Paystack (the payer's email and name) stay there, and the tombstones of a deleted workspace's provider references (no personal data) have no retention limit; both are for this decision.

## Owner actions (before the flag goes on in staging)

1. Create a Stripe account in **test mode (sandbox)** and a Paystack account in **test mode**. Claude does not create vendor accounts.
2. Stripe: create the Products and recurring Prices from the founder's prices (D1), one per plan, currency and interval; register a webhook endpoint `https://<staging host>/api/v1/billing/webhooks/stripe` with the events `checkout.session.completed`, `checkout.session.expired`, `checkout.session.async_payment_succeeded`, `checkout.session.async_payment_failed`, `customer.subscription.created`, `customer.subscription.updated`, `customer.subscription.deleted`, `customer.subscription.paused`, `customer.subscription.resumed`, `invoice.paid`, `invoice.payment_failed`, `invoice.finalized` and `invoice.voided`; copy its `whsec_` signing secret.
3. Paystack: create the plans (monthly and annually, NGN) from D1; set the webhook URL `https://<staging host>/api/v1/billing/webhooks/paystack` on the test integration; create a webhook signing secret (`whsec_`).
4. Set on staging: `CLOUDOPTICS_BILLING_STRIPE_SECRET_KEY` (`sk_test_` or a restricted `rk_test_` key), `CLOUDOPTICS_BILLING_STRIPE_WEBHOOK_SECRET`, `CLOUDOPTICS_BILLING_PAYSTACK_SECRET_KEY` (`sk_test_`), `CLOUDOPTICS_BILLING_PAYSTACK_WEBHOOK_SECRET`, `CLOUDOPTICS_BILLING_CATALOGUE_JSON` (the real catalogue with the vendors' price ids and plan codes, `"placeholder": false`), `CLOUDOPTICS_BILLING_DESIGN_PARTNERS` (and the end date if D3 sets one), then `CLOUDOPTICS_BILLING_ENABLED=true`. Each secret is a secret-type variable.
5. Name Stripe and Paystack on the legal pages as decision D8 settles (ADR-025); the privacy notice already says invoices are kept.
6. Set `CLOUDOPTICS_PLATFORM_ADMIN_EMAILS` on staging if it is empty: billing alerts (section 5a) go there, and with billing on the settings guard refuses to start without it.
7. In Paystack test mode, before billing goes on: check that a subscription a payment creates has `createdAt` at or after the charge's `paid_at` (the binding in section 5 relies on it), and that a disabled subscription still reports its `next_payment_date` (the change's start date no longer depends on it after the first attempt, but the page and the change preview read it), and that Verify Transaction names the plan of a plan payment in `plan_object.plan_code` or `plan` (the documented example is a payment with no plan: `{}` and `null`; without it, a payment for a deleted workspace may end a subscription on any of the payer's plans that no workspace holds). Also confirm annual billing dates in test mode (review round 3, F3): a subscription an annual payment creates first charges 361 to 367 days after the payment (`NEXT_PAYMENT`; Paystack documents only the monthly rule), including for a payment on the 29th to the 31st; and that Fetch Customer by customer code answers the customer's integer `id` (a change's look for what it made relies on it, section 6). Also confirm the fixed charge time (review round 4): two subscriptions of one customer bought hours apart on the same day of the month report the same `next_payment_date`, to the second, as the documented examples suggest (section 6, "The same renewal day"); if Paystack keeps the time of purchase instead, the stray rules are stricter than they need be, never looser.
8. Run the exit gate in test mode on staging: one paid sign-up with a Stripe test card and one with a Paystack test card.

## Where the docs disagree (reported, not resolved here)

- Paystack's webhook page documents the timestamped `Paystack-Signature` and still shows the legacy `x-paystack-signature` examples. Both are implemented, the legacy one only without a signing secret. On 25 Dec 2026 (review round 1) the copy at docs-v2.paystack.com documented only `x-paystack-signature` (HMAC-SHA512 of the body with the secret key), and paystack.com/docs answered 403 to automated reads, so the timestamped scheme could not be read again. Check the dashboard's signing-secret page before billing goes on (owner action 3).
- Paystack's Subscriptions page describes `attention` as an issue "while trying to charge the customer's card" and also says "Subscriptions aren't retried". The grace period (section 4) does not rely on a retry.
- Stripe's preview (review round 2, nit 10): the review suggested the invoice's `amount_due` for the amount charged now. Stripe's Create a preview invoice says "The recommended way to get only the prorations being previewed on the invoice is to consider line items where `parent.subscription_item_details.proration` is `true`", and the preview is the upcoming invoice, which also holds the next period's charge (read 26 Dec 2026). The sum of the proration lines is kept.
- Paystack's verify page says webhooks are "the preferred option for confirming a transaction status, but we currently send webhook events for just successful transactions". We verify on every `charge.success` and refresh on the success page, so a failed or abandoned payment is seen by the refresh or the checkout's expiry.

## Sources (read 25 Dec 2026)

Stripe:

- Webhooks: signatures (`Stripe-Signature`, `t`, `v1`, HMAC-SHA256 of `{t}.{payload}`, the raw body, tolerance, several `v1` while rolling secrets, "Don't use a tolerance value of 0"), retries and order ("Stripe doesn't guarantee the delivery of events in the order that they're generated"): https://docs.stripe.com/webhooks
- Webhook signature errors: https://docs.stripe.com/events/manage-webhook-endpoints
- Event object and Retrieve an event (`GET /v1/events/{id}`): https://docs.stripe.com/api/events/object, https://docs.stripe.com/api/events/retrieve
- Domains and IP addresses (webhook IPs): https://docs.stripe.com/ips
- Checkout Sessions (create, object, retrieve, expire; `client_reference_id`, `expires_at`, `payment_status`): https://docs.stripe.com/api/checkout/sessions/retrieve, https://docs.stripe.com/api/checkout/sessions/expire
- Subscriptions (object, retrieve, update, cancel; items carry the period; `ended_at`): https://docs.stripe.com/api/subscriptions/object, https://docs.stripe.com/api/subscriptions/update, https://docs.stripe.com/api/subscriptions/cancel
- Subscription items and Prices (`unit_amount`, `recurring.interval`, `interval_count`): https://docs.stripe.com/api/subscription_items/object, https://docs.stripe.com/api/prices/object
- How subscriptions work (statuses; "Revoke access to your product when the subscription is `unpaid`"): https://docs.stripe.com/billing/subscriptions/overview
- Subscription webhooks: https://docs.stripe.com/billing/subscriptions/webhooks
- Change the price of existing subscriptions, and Prorations (`proration_behavior`, `always_invoice`, `none`): https://docs.stripe.com/billing/subscriptions/change-price, https://docs.stripe.com/billing/subscriptions/prorations
- Pending updates (`payment_behavior=pending_if_incomplete`): https://docs.stripe.com/billing/subscriptions/pending-updates
- Invoices (object, list; `parent.subscription_details.subscription`): https://docs.stripe.com/api/invoices/object, https://docs.stripe.com/api/invoices/list
- Customer portal sessions (considered, not used): https://docs.stripe.com/api/customer_portal/sessions/create
- Idempotent requests ("up to 255 characters long"; removed "after they're at least 24 hours old"): https://docs.stripe.com/api/idempotent_requests
- Versioning (current version 2026-12-16.endive): https://docs.stripe.com/api/versioning
- API keys (test and restricted keys): https://docs.stripe.com/keys
- Testing and test clocks: https://docs.stripe.com/testing, https://docs.stripe.com/billing/testing/test-clocks
- Security guide (Checkout and PCI): https://docs.stripe.com/security/guide

Paystack:

- Webhooks (`Paystack-Signature`, `whk_` key ids, HMAC-SHA512 of `t.body` with the signing secret, 300 seconds, 401 on failure; legacy `x-paystack-signature`; IPs 52.31.139.75, 52.49.173.169, 52.214.14.220): https://paystack.com/docs/payments/webhooks
- Verify Payments (statuses; "Verify a transaction ... from your server using your transaction reference"): https://paystack.com/docs/payments/verify-payments
- Accept Payments (Initialize Transaction): https://paystack.com/docs/payments/accept-payments
- Subscriptions (statuses `active`, `non-renewing`, `attention`, `completed`, `cancelled`; "Subscriptions aren't retried"; start date to "switch a customer to a different plan"): https://paystack.com/docs/payments/subscriptions
- Transaction API (initialize, verify; "Amount should be in the subunit of the supported currency"): https://paystack.com/docs/api/transaction
- Plan API and Subscription API (create, list, fetch, enable, disable; `email_token`, `next_payment_date`): https://paystack.com/docs/api/plan, https://paystack.com/docs/api/subscription
- API keys (test and live keys): https://paystack.com/docs/api/#authentication

Read again for review round 1 (25 Dec 2026):

- Stripe, Create a Checkout Session (`expires_at` 30 minutes to 24 hours after creation; `subscription_data.billing_mode`): https://docs.stripe.com/api/checkout/sessions/create
- Stripe, Expire a Checkout Session (only an `open` session): https://docs.stripe.com/api/checkout/sessions/expire
- Stripe, Billing mode (`flexible`): https://docs.stripe.com/billing/subscriptions/billing-mode
- Stripe, Create a preview invoice (`subscription_details[items]`, `proration_behavior`, `proration_date`; lines' `parent.subscription_item_details.proration`): https://docs.stripe.com/api/invoices/create_preview
- Stripe, Prorations (preview a change, then make it with the same `proration_date`; unpaid invoices): https://docs.stripe.com/billing/subscriptions/prorations
- Stripe, Update and Cancel a subscription (`DELETE` cancels at once): https://docs.stripe.com/api/subscriptions/update, https://docs.stripe.com/api/subscriptions/cancel
- Stripe, Idempotent requests (first answer saved and returned again; other parameters with the same key refused; V4 UUIDs; no effect on GET and DELETE): https://docs.stripe.com/api/idempotent_requests
- Stripe, IP addresses (webhooks): https://docs.stripe.com/ips
- Paystack, Webhooks, Subscriptions, Subscription API (list `perPage`, `page`, `customer`; create, fetch, enable, disable; `most_recent_invoice`), Transaction API and Verify Payments: https://docs-v2.paystack.com/docs/payments/webhooks/, https://docs-v2.paystack.com/docs/payments/subscriptions/, https://docs-v2.paystack.com/docs/api/subscription/, https://docs-v2.paystack.com/docs/api/transaction/, https://docs-v2.paystack.com/docs/payments/verify-payments/ (paystack.com/docs answered 403 to automated reads)
- W3C, Understanding SC 3.3.4 Error Prevention (Legal, Financial, Data), and technique H71 (fieldset and legend for a group of radio buttons): https://www.w3.org/WAI/WCAG22/Understanding/error-prevention-legal-financial-data.html, https://www.w3.org/WAI/WCAG22/Techniques/html/H71

Read again for review round 2 (26 Dec 2026):

- Paystack, Subscriptions (monthly billing on the day of the month the subscription was created, the 28th for the 29th to the 31st; intervals; "the customer's most recent authorization" unless one is given): https://docs-v2.paystack.com/docs/payments/subscriptions/
- Paystack, Subscription API (Create Subscription `authorization`, `start_date`) and Transaction API (Verify Transaction `authorization`, `plan_object`): https://docs-v2.paystack.com/docs/api/subscription/, https://docs-v2.paystack.com/docs/api/transaction/
- Stripe, Create a preview invoice (proration lines; the upcoming invoice): https://docs.stripe.com/api/invoices/create_preview
- Python, `asyncio.timeout`: https://docs.python.org/3/library/asyncio-task.html#asyncio.timeout
- W3C, Understanding SC 2.4.3 Focus Order: https://www.w3.org/WAI/WCAG22/Understanding/focus-order.html

Read again for review round 3 (26 Dec 2026; paystack.com/docs again answered 403 to automated reads, docs-v2 read instead):

- Paystack, Webhooks (types of events: `subscription.create`, "A subscription has been created"; no example payload for it): https://docs-v2.paystack.com/docs/payments/webhooks/
- Paystack, Subscriptions ("A `subscription.create` event is sent to indicate that a subscription was created for the customer who was charged"; the subscription events in order): https://docs-v2.paystack.com/docs/payments/subscriptions/
- Paystack, Customer API (Fetch Customer, `GET /customer/:email_or_code`, "An email or customer code for the customer you want to fetch"; `data.id`, `data.customer_code`): https://docs-v2.paystack.com/docs/api/customer/

Read again for review round 4 (30 Dec 2026, docs-v2):

- Paystack, Subscription API: Fetch Subscription's example (`createdAt` `2016-03-30T00:01:04.000Z`, `next_payment_date` `2016-04-28T07:00:00.000Z`, `cron_expression` `0 0 28 * *`), List Subscriptions' example (`createdAt` `2016-10-01T10:59:59.000Z`, `next_payment_date` `2016-10-15T00:00:00.000Z`), Create Subscription's `start_date` ("Set the date for the first debit. (ISO 8601 format)"): https://docs-v2.paystack.com/docs/api/subscription/

Read for review round 5 (30 Dec 2026), for the staff runbook (docs/11g RB-26):

- Paystack Support, "Subscriptions and Plans" (cancelling a customer's subscription from the Plans, Subscribers or Subscriptions page: View Subscription, then Cancel Subscription at the bottom of the right side): https://support.paystack.com/en/articles/2133058
- Paystack, Subscriptions ("Cancelling a subscription will also trigger events": `subscription.not_renew`, then `subscription.disable` on the next payment date; the statuses, `non-renewing`: "currently active, but we won't be charging it on the next payment date"): https://docs-v2.paystack.com/docs/payments/subscriptions/

Standards:

- PCI SSC FAQ 1588 (SAQ A eligibility for redirects and iframes; the script criterion applies to embedded payment forms): https://www.pcisecuritystandards.org/faqs/1588
- OWASP ASVS 5.0.0, chapters V2 (validation and business logic), V11 (cryptography), V13 (configuration), V15 (secure coding and architecture), V16 (logging): https://github.com/OWASP/ASVS/tree/v5.0.0/5.0/en

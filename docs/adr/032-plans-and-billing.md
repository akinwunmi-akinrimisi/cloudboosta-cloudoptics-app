# ADR-032: Plans and billing (PRD v2 stage 4a): Stripe and Paystack in test mode, hosted checkout, a provider-read state machine, plan limits, off by default

**Status:** Proposed 25 Dec 2026 (PRD v2 stage 4a; built against each vendor's test mode with the setting off, founder rule of 24 Dec 2026). Prices are placeholders until the founder sets them (decision D1).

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

`billing/providers/base.py` defines `PaymentProvider` (name, currencies, intervals, webhook IPs, checkout hosts) with three parts: `webhooks` (verify, read), `checkout` (start, read) and `subscriptions` (fetch, change, cancel, resume). `billing/providers/registry.py` registers Stripe and Paystack lazily, as `providers/registry.py` does for clouds, and `for_currency` picks one. Routes and jobs never import a vendor module.

Both adapters speak HTTP through `providers/http.py`: the secret key goes only in the `Authorization` header, never in a URL, log or error. Answers over 1 MiB are refused. Errors carry the HTTP status and Stripe's error `code`/`type` only, never a body, and say whether to retry (408, 409, 425, 429 and 5xx). Tests swap the transport for `httpx.MockTransport` fakes (`tests/fake_stripe.py`, `tests/fake_paystack.py`) that answer with the documented objects. No test or run calls a vendor.

**Stripe** (`providers/stripe.py`): every request sends `Stripe-Version: 2026-12-16.endive` (the current version, "Versioning", read 25 Dec 2026) and every POST an `Idempotency-Key` ("up to 255 characters long"; keys are removed "after they're at least 24 hours old"). A checkout uses the key `checkout-<our checkout id>`, so a retried request is the same session.

**Paystack** (`providers/paystack.py`): JSON bodies, amounts in kobo ("Amount should be in the subunit of the supported currency", Transaction API), references `co-<uuid>`. Paystack has no idempotency header; the reference is unique per transaction, so the same checkout cannot start twice.

Both refuse any object in live mode (Stripe `livemode: true`, Paystack `domain` other than `test`) and the settings accept only test keys (`sk_test_`/`rk_test_` for Stripe, `sk_test_` for Paystack). Going live is a later change after the founder's decisions.

### 3. Checkout is the vendor's hosted page (PCI DSS SAQ A)

A paid sign-up is a redirect to Stripe Checkout (`checkout.stripe.com`) or Paystack's checkout (`checkout.paystack.com`). Card details never reach Cloudoptics: no card field, no iframe and no vendor script on our pages. The PCI SSC's FAQ 1588 says a merchant whose site redirects the customer to a PCI DSS compliant third-party payment page stays eligible for SAQ A, and that the new SAQ A criterion about scripts applies to pages that embed the payment form in an iframe, not to a redirect. **Cloudoptics stays within SAQ A.** The web page only follows the URL the API returns; the API checks that the URL's host is the vendor's checkout host before returning it.

`POST /v1/tenants/{id}/billing/checkout` takes a plan, a currency and an interval. **The client never sends an amount**: any other field is refused with 422, not ignored (ASVS 5.0 2.2.1). The server picks the catalogue price (the partner price for a design partner), records a `billing_checkout` row with that price and amount, and asks the provider for a session:

- Stripe: `mode=subscription`, one line item at the catalogue `price`, `client_reference_id` and metadata set to our checkout id and workspace id (on the session and on `subscription_data`), `expires_at` 30 minutes ahead (Stripe's minimum), success and cancel URLs built from the server's own `app_url` (no open redirect). No email is sent to Stripe.
- Paystack: Initialize Transaction with the admin's email (Paystack requires one), the amount in kobo as a string, `NGN`, our reference, the plan code and the callback URL.

The request holds no database connection while the provider answers (`db.release` and `db.resume`, 3a-HOLD). A workspace has at most one open checkout: a partial UNIQUE index on `billing_checkout (tenant_id) WHERE status IN ('starting', 'open')` and a row lock on the account make two requests at once start one session (ASVS 5.0 2.3.4). The same plan, currency and interval again gets the open session's URL back. A provider error marks the checkout failed, frees the slot and answers 502 `payment_provider_unavailable`, with nothing charged. A checkout left open for 30 minutes expires; a payment made after that is still honoured when its event arrives (the money is never lost).

Refusals (409): `deletion_scheduled`, `already_subscribed`, `below_band` (the spend band needs a higher plan), `checkout_open` (another offer is open); 422 `no_price` when the catalogue has no price for the choice.

### 4. The billing state machine (`billing/state.py`)

A workspace's billing state is one of `free`, `trialing`, `active`, `past_due` or `canceled`. It is pure code with no database or clock. It changes only by applying a **fact**: the state of one provider subscription **as read from the provider's API** when the event is processed, stamped `as_of` with the time of that read. Webhook bodies are never facts. Because each fact is a fresh read, the newest read wins whatever order events arrive in (Stripe: "Stripe doesn't guarantee the delivery of events in the order that they're generated"), and the same fact twice changes nothing.

Guards, in order, each leaving the account unchanged with a reason:

1. `stale`: the fact was read before the newest fact applied.
2. `other_subscription`: a subscription the workspace is not bound to and that did not come from a checkout this workspace started. A workspace binds to a subscription only through its own checkout, so another workspace's subscription can never move it.
3. `incomplete`: a first payment not made yet binds nothing.
4. `second_subscription`: a new subscription while the bound one is still live (trialing, active, past due, or canceled with paid time left). Never two at once.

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

**Features are never cut mid-period** (PRD §7). `past_due` keeps the plan for a grace period of 14 days from the first past-due read (`PAST_DUE_GRACE`, decision D5; Paystack does not retry: "Subscriptions aren't retried"). `canceled` keeps the plan until `period_end`, then `settle` makes the account free while keeping the binding, so a late payment on the same subscription still restores it. A downgrade keeps the higher plan (`kept_plan`) until the end of the period paid at its price. Non-payment (`revoked`) and `ended` take effect at once: they are not "going over a band". A canceled Paystack subscription that carries no next payment date keeps the period end already known.

`effective_plan(account, now)` gives the plan whose features apply now; a design partner gets Scale (section 7).

Tests (`tests/test_billing_state.py`) run every provider status from every state, every order and duplication of a whole lifecycle (each permutation ends where the in-order run ends), and each guard.

### 5. Webhooks

`POST /v1/billing/webhooks/{stripe|paystack}` (served under `/api` on staging and production). In order:

1. **The flag**: off, 404 before anything is read.
2. **Source address**: only the vendor's published addresses (`billing_webhook_check_ip`, on by default): Stripe's 15 webhook IPs (Stripe, "IP addresses") and Paystack's 52.31.139.75, 52.49.173.169 and 52.214.14.220 (Paystack, "Webhooks"). The client address comes from the platform's trusted header (`client_ip`). Others get 403. This is defence in depth; the signature is the control.
3. **Size**: over 256 KB is refused (413): a declared length at once, and a body sent without one is read in chunks and no further than the cap.
4. **Signature on the raw body**, before any JSON parsing or database work (`billing/signatures.py`), compared with `hmac.compare_digest` against every candidate (no early exit; ASVS 5.0 11.2.4):
   - Stripe: `Stripe-Signature` holds `t` and one or more `v1`; `v0` and other entries are ignored. The expected `v1` is the hex HMAC-SHA256 of `"{t}.{body}"` keyed with the endpoint's `whsec_` secret. Any `v1` may match (several during secret rolling). Only after a match is `t` checked: more than 300 s from the server's clock either way is refused. The tolerance can never be 0 (Stripe: "Don't use a tolerance value of 0"). A failure answers 400.
   - Paystack: `Paystack-Signature: t=...,v1=whk_<key id>:<hex>` (one or two `v1` during a rotation); the expected value is the hex HMAC-SHA512 of `t + "." + body` keyed with the whole `whsec_` signing secret, and `t` must be within 300 s either way. A failure answers 401, as Paystack's page shows. Until the account has a signing secret Paystack sends only the legacy `x-paystack-signature` (HMAC-SHA512 of the body keyed with the secret key, no timestamp). It is checked **only when no signing secret is configured**, so the timestamped check can never be downgraded to the legacy one.
5. **Replay and duplicates**: the event is stored in `billing_event` under the primary key (provider, dedup key) with `ON CONFLICT DO NOTHING`. The key is Stripe's event id; Paystack events carry no id, so it is the SHA-256 of the body. A replayed or duplicated delivery is answered 200 and not processed again. With the timestamp tolerance this stops replays for both vendors. Only the event type and the reference of the object to read are stored, never the body.
6. **Answer at once**: 200 `{"received": true}`. Event types we do not use are stored as `ignored` and never read. The rest is the job's (`billing/jobs.py`, task `billing.process_event` on the `billing` queue, one at a time per provider; inline in tests).

The job claims the event (`attempts + 1`, at most 8), then **reads the object from the provider's API with no database connection held**:

- Stripe: `GET /v1/events/{id}` (the event as Stripe has it, so a forged id that passed the signature is still unknown to Stripe), then the checkout session (and its invoice), subscription or invoice it names.
- Paystack: `charge.success` is checked with Verify Transaction (`GET /transaction/verify/{reference}`): "Verify a transaction ... from your server using your transaction reference". Then the customer's subscriptions are listed. `subscription.*` and `invoice.*` fetch the subscription.

Every price in a reading must be the catalogue's: a Stripe price whose `unit_amount`, currency or interval differ, or a Paystack plan whose `amount`, currency or interval differ, is refused (`RefusedReadingError`; the event is marked failed and nothing changes). A Stripe subscription with more than one item, or a quantity other than 1, is refused. A paid checkout whose amount or currency differ from the row the server wrote is refused and audited `billing.amount_mismatch`. **Amounts and plans in webhook bodies are never used.**

Applying the reading runs in one transaction. `billing_owner(provider, kind, ref)` (SECURITY DEFINER, fixed `search_path`, executable only by the app role) returns the workspace a checkout, session, subscription or customer belongs to; with no owner yet (Stripe may send `customer.subscription.created` before `checkout.session.completed`), the event stays pending and the sweep retries it. The job then scopes the session to that workspace (RLS), locks its account row and applies the facts. A provider error that may pass is retried; a refused reading is failed. A periodic sweep (every 5 minutes, only with billing on) re-queues pending events older than 2 minutes and forgets closed ones after 30 days.

### 6. Upgrade, downgrade, cancel

Routes (admin only): `POST .../billing/change`, `.../cancel`, `.../resume`, and `.../checkout/{id}/refresh` (the success page reads the checkout at once rather than waiting for the webhook). Each audits the request (`billing.plan_change_requested`, `billing.cancel_requested`, `billing.resume_requested`), then calls the provider without a database connection held, then applies what the provider answers through the same state machine.

- **Stripe** ("Change the price of existing subscriptions", "Prorations"): an upgrade updates the subscription item's price with `proration_behavior=always_invoice` and `payment_behavior=pending_if_incomplete`, so the difference is invoiced now and the change only happens if it is paid. A downgrade uses `proration_behavior=none`: no credit, and the higher plan is kept to the period end (section 4). Cancel and resume set `cancel_at_period_end`.
- **Paystack** ("Subscriptions": a start date is for "when you want to switch a customer to a different plan"): the current subscription is disabled first, then a new one is created on the new plan with `start_date` set to the old one's `next_payment_date`. The change is scheduled for the next payment date, with no proration (decision D6). Until then the checkout row is `scheduled`, the API shows `scheduledChange`, and resume is refused (409 `change_scheduled`). Cancel is Disable and resume is Enable, each followed by a fetch.

Refusals: `not_subscribed`, `canceling`, `same_plan`, `below_band`, `change_scheduled`, `no_price`, `checkout_open`.

**Every plan change is audited.** `billing.plan_changed` is written, with the plan, status, period end and kept plan before and after, only when what the customer has actually changes. A newer read of the same state (only `as_of` moved) writes nothing. Checkout start, amount mismatches, duplicate subscriptions and each request above are audited too.

### 7. Plan limits, the spend band and design partners

**Free includes one cloud account** (PRD §7). With billing on, `service.require_cloud_account_room` runs where a connection is created: AWS `create_connection` (a reconnect too), the AWS connect intent, the AWS stack callback, and the Google Cloud, Azure and DigitalOcean create paths (those three are Phase 7 and hidden, but their routes exist). A transaction-level advisory lock per workspace makes two requests at once count one after the other. A Free workspace with one live connection gets 403 `plan_limit` with plain words. **Nothing already connected is ever disconnected**, and with billing off nothing changes.

**The spend band** is the average of the last three full months of AWS cost (`cost_daily.effective_cost_usd`, charge categories Usage and Purchase), over the months that have data, rounded once half-even to cents. Going over a band **never cuts anything**: the page shows a notice with `appliesFrom` (the end of the period paid for, or the first of next month), and checkout or change to a plan below the band is refused (409 `below_band`). Whether a band change moves the customer automatically at the next cycle is decision D4; until then it is notice-only.

**Design partners** (PRD §7: "free during beta plus a launch discount"): `billing_design_partners` lists workspace ids, with an optional end date `billing_design_partner_until` (decision D3). A listed workspace has Scale's features without paying, and its checkout uses the partner price where one is set.

**Naira price lock**: the first NGN annual subscription records `price_locked_until` (12 months, from the catalogue). Paystack charges the plan's amount at each renewal, so the lock holds as long as the plan code is unchanged; a retired price stays recognised for those customers.

### 8. Money

Amounts are integers in the payer's currency's ISO 4217 minor unit (cents, pence, kobo) everywhere in the API and the database, and decimal strings in major units only where shown (`amount_text`). The CUR rule holds: the API rounds once, half-even, to the minor unit (`catalogue.money` for the band average; prices are exact by construction, and `to_minor` refuses digits beyond the minor unit rather than rounding). The web formats only. No floating point.

### 9. Data, isolation and deletion (migration 0085)

- `billing_account`: one row per workspace that has started a checkout (state, provider references, the Stripe item or Paystack email token, the price). No card data, names or emails. FORCE RLS; deleted with the workspace (`privacy/deletion.py` TABLES).
- `billing_checkout`: each checkout and scheduled Paystack change (catalogue price, amount, status, provider references). FORCE RLS; deleted with the workspace.
- `billing_invoice`: invoices and payments read from the provider (minor units, status, dates, references; no hosted links, names or emails). FORCE RLS, no DELETE grant to the app role, and **kept** when the workspace is deleted (KEPT, for tax and accounting records), so it has no foreign key to `tenant`.
- `billing_event`: the shared webhook inbox (no workspace data).
- `billing_owner`: the lookup in section 5. The schema owner on the managed cluster is not a superuser and FORCE RLS binds it, so two SELECT policies for the owner let the function see every account and checkout. Its result is a workspace id only.

A workspace with a live paid subscription cannot be scheduled for deletion (409 `paid_plan_active`): cancel first, so nobody is charged for a deleted workspace. Expand only; the down migration drops the four tables and the function.

The legal pages' facts (ADR-025, `apps/site/src/data/legal.json`) follow the code: `api.stripe.com` and `api.paystack.co` are classified as "Stripe and Paystack (not switched on)", and `billing_invoice` is in the tables a workspace deletion keeps, which the privacy notice's retention table states.

### 10. Settings and secrets

`billing_enabled` (off), `billing_catalogue_json`, `billing_stripe_secret_key`, `billing_stripe_webhook_secret`, `billing_paystack_secret_key`, `billing_paystack_webhook_secret`, `billing_webhook_check_ip` (on), `billing_design_partners`, `billing_design_partner_until`. The four secrets are `SecretStr`, read from the environment only, never logged or returned. Webhook secrets are separate from API keys and must start with `whsec_`; API keys must be test keys. Settings use `hide_input_in_errors`, so a refused value is never echoed in an error. In staging and production, the settings guard refuses to start with billing on if a secret is missing or the catalogue is the placeholder. They are not in `infra/digitalocean/provision.py`: the owner sets them when turning billing on (owner actions).

### 11. Off by default

With `billing_enabled` off, every billing route answers 404 from a router dependency, the limit checks return at once, the sweep does nothing and no provider is called (tested by counting fake-provider requests). The webhooks answer 404 before anything is read. The workspace routes check the caller first, as every workspace route does, so the API-wide checks hold for them too: no sign-in is 401, a connect-invite session is refused (`test_connect_invites.py`), and a support session's write is 403 `support_read_only` (`test_support_access.py`). The webhook route is listed among the public routes, proven by its signature. The workspace read (`GET /v1/tenants/{id}`) carries `billing` (true only while it is on), so the web shows the Settings page to admins only then.

### 12. The web page

Settings → Plan and billing (`/settings/billing`), admins only, behind the same setting, in its own lazy chunk (`area-billing`). It sends the plan, currency and interval, never an amount, and goes only to `https://checkout.stripe.com` or `https://checkout.paystack.com`. It formats the API's decimal strings and does no arithmetic on money. Back from the hosted page it reads the checkout once. The demo has billing off.

## Threat model (STRIDE)

| Threat | Where | Control |
|---|---|---|
| **S**poofing: a forged webhook | webhooks | HMAC signature on the raw body, constant time, Stripe `v1` only; Paystack timestamped signature with no downgrade to legacy; published IPs; Stripe event re-read by id from Stripe |
| Spoofing: a member or viewer changes the plan | routes | `AdminAccess` on every route; tested per role |
| **T**ampering: a body names another amount or plan | webhooks, job | Bodies never used; every fact is a provider read; prices must match the catalogue in amount, currency and interval; checkout amount and currency must match the row the server wrote |
| Tampering: the client names an amount | checkout | Unknown fields refused; the server picks the price |
| Tampering: a price or plan edited in the vendor dashboard | job | Refused (`RefusedReadingError`): not the catalogue's amount or interval |
| **R**epudiation: who changed the plan, and when | all | Audit: checkout started, change, cancel and resume requested, `billing.plan_changed` (before and after), amount mismatch, duplicate subscription |
| **I**nformation disclosure: card data | checkout | Hosted pages only (SAQ A); no card data touches Cloudoptics |
| Information disclosure: keys and secrets | settings, HTTP | `SecretStr`, env only, never logged or returned; `Authorization` header only; errors carry status and code only; validation errors hide input |
| Information disclosure: another workspace's billing | data | FORCE RLS on the three tables; `billing_owner` returns an id only; cross-tenant tests |
| **D**enial of service: a webhook flood or huge bodies | webhooks | 256 KB cap, signature first, IP allow-list, dedup; processing is queued and capped at 8 attempts |
| Denial of service: a slow provider holds database connections | routes, job | No connection held during provider calls (3a-HOLD); timeouts; 1 MiB answer cap |
| **E**levation of privilege: one workspace's payment moves another | job | A subscription binds only through the workspace's own checkout (`other_subscription`); UNIQUE provider references per workspace; owner lookup by our checkout id; a reading for another workspace from a request is refused |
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
- Stripe and Paystack become sub-processors: the legal pages' sub-processor list (ADR-025) must name them before billing is on. Paystack receives the paying admin's email; Stripe receives none from us (the customer types theirs on Stripe's page).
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
- **D5** Past-due grace period (14 days built).
- **D6** Paystack plan changes take effect at the next payment date with no proration (built), or a one-off charge for the difference.
- **D7** Whether an AWS Organization (management account with members) counts as one cloud account on Free.
- **D8** For the legal review of the ADR-025 pages, before payments go live: whether Stripe and Paystack act as sub-processors or for themselves (Paystack receives the payer's email; both take card details on their own pages), and how long invoice records are kept after a workspace is deleted (no purge is built yet).

## Owner actions (before the flag goes on in staging)

1. Create a Stripe account in **test mode (sandbox)** and a Paystack account in **test mode**. Claude does not create vendor accounts.
2. Stripe: create the Products and recurring Prices from the founder's prices (D1), one per plan, currency and interval; register a webhook endpoint `https://<staging host>/api/v1/billing/webhooks/stripe` with the events `checkout.session.completed`, `checkout.session.expired`, `checkout.session.async_payment_succeeded`, `checkout.session.async_payment_failed`, `customer.subscription.created`, `customer.subscription.updated`, `customer.subscription.deleted`, `customer.subscription.paused`, `customer.subscription.resumed`, `invoice.paid`, `invoice.payment_failed`, `invoice.finalized` and `invoice.voided`; copy its `whsec_` signing secret.
3. Paystack: create the plans (monthly and annually, NGN) from D1; set the webhook URL `https://<staging host>/api/v1/billing/webhooks/paystack` on the test integration; create a webhook signing secret (`whsec_`).
4. Set on staging: `CLOUDOPTICS_BILLING_STRIPE_SECRET_KEY` (`sk_test_` or a restricted `rk_test_` key), `CLOUDOPTICS_BILLING_STRIPE_WEBHOOK_SECRET`, `CLOUDOPTICS_BILLING_PAYSTACK_SECRET_KEY` (`sk_test_`), `CLOUDOPTICS_BILLING_PAYSTACK_WEBHOOK_SECRET`, `CLOUDOPTICS_BILLING_CATALOGUE_JSON` (the real catalogue with the vendors' price ids and plan codes, `"placeholder": false`), `CLOUDOPTICS_BILLING_DESIGN_PARTNERS` (and the end date if D3 sets one), then `CLOUDOPTICS_BILLING_ENABLED=true`. Each secret is a secret-type variable.
5. Add Stripe and Paystack to the sub-processor list (ADR-025) and note kept invoices in the privacy notice.
6. Run the exit gate in test mode on staging: one paid sign-up with a Stripe test card and one with a Paystack test card.

## Where the docs disagree (reported, not resolved here)

- Paystack's webhook page documents the timestamped `Paystack-Signature` and still shows the legacy `x-paystack-signature` examples. Both are implemented, the legacy one only without a signing secret.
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

Standards:

- PCI SSC FAQ 1588 (SAQ A eligibility for redirects and iframes; the script criterion applies to embedded payment forms): https://www.pcisecuritystandards.org/faqs/1588
- OWASP ASVS 5.0.0, chapters V2 (validation and business logic), V11 (cryptography), V13 (configuration), V15 (secure coding and architecture), V16 (logging): https://github.com/OWASP/ASVS/tree/v5.0.0/5.0/en

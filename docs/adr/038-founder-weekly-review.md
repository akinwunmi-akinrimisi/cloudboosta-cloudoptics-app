# ADR-038: Founder weekly review

Status: Proposed 30 Dec 2026; sending, completeness, link clean-up and accessibility revised
31 Dec 2026 (review round 1); timeouts, inactive addresses, one person at a time, late accounts
in the forecast and the switch's route revised 31 Dec 2026 (review round 2); the longest wait
before a refusal, one TLS context, and accounts whose bills stopped before the two weeks revised
31 Dec 2026 (review round 3); every email that is tried again sent at most once, §8 (EMAIL-ONCE,
31 Dec 2026).

PRD v2 REV (docs/15_prd_v2.md, "REV — Founder weekly review", AC1 to AC5) and CRD AC4.

## Context

The weekly digest (PRD US-6.4, `reporting/digest.py`) is a list of what happened: spend, every
open recommendation count, budgets, anomalies. REV asks for one page a founder can act on in
fifteen minutes: spend last week against the week before, the month-end forecast, the budget
alert check, the credits, and at most five actions, each with an owner, the saving, the risk and
the exact steps, marked done or "not relevant" from the email or the app.

## Decision

### 1. What replaces the digest, and the switch

`Settings.weekly_review` (env `CLOUDOPTICS_WEEKLY_REVIEW`), off by default; no deployment
spec sets it (`test_review.py` reads both App Platform specs). Off, the hourly
`digest.weekly` job sends today's digest, unchanged, and the review's routes answer 404 and the
app shows no link. On, the same job sends the review instead (`reporting/review.py`): no new
job, the same hour (Monday from 07:00 in the workspace's time zone, `digest.due`), the same
preference (the members who get the weekly digest), the same email log key per person and week
(`digest:<week start>:<email>`). So a person gets the digest or the review in a week, never
both, and never two of either, including when the switch changes during a Monday (a deploy):
whichever kind went first holds the key.

Each environment turns it on by itself, staging first, so it is a GitHub variable, not a spec
value (docs/11g RB-18, switches): the variable `WEEKLY_REVIEW` = `true` in Staging setup's
environment, then a Staging setup run; after the test on staging, `PRODUCTION_WEEKLY_REVIEW` =
`true` in `production`, then Production setup with `release: current`. To switch it off, set the
variable to `false` and run the setup again (deleting the variable keeps the value on the app).
Never in the DigitalOcean console: the next run undoes it. Before the first Monday with it on,
read the Monday checks in docs/11g RB-12 (step 6).

At most once is the choice. Postmark documents no idempotency key ("At this time, Postmark does
not currently support an idempotency key feature": Postmark, "What is an idempotency key?",
updated 2 Dec 2026, read 31 Dec 2026), and its Email API page documents no retry or
de-duplication (read 31 Dec 2026). So a send again after an unclear outcome could deliver a
second email, with a second set of live links. The review therefore works **one person at a
time** (`review.send_due`):

1. one short transaction reads who still waits and makes the review (`review.plan`); the first
   run of a week stores its actions;
2. for each person: a short transaction claims their line (`notification.status = 'sending'`,
   migration 0094) and makes their email and links, and commits (`review.claim`); Postmark is
   called with no connection held (ADR-029 §8); a third short transaction writes the outcome.

A worker that stops mid-run (a deploy's SIGTERM past its grace period, an out-of-memory kill, a
cancelled job) so loses at most the one email in flight; the next hourly run sends everyone else.
An error in one person's claim, email or record (`review._send_one`) is logged with its type and
the workspace id, never an address (`weekly review for tenant <id>: one person's email could not
be made or recorded (<type>); the others go on, and the next run tries that person again unless
their line is already 'sending'`), and the run goes on to the next person. An error before the
claim commits leaves the line as it was (none, or `failed`), so the next run tries that person;
one after it leaves the line `sending`, which is never sent again (as for any unknown outcome).

The outcome (`notifications.email.attempt`) is one of four:

- **sent**: Postmark answered 200.
- **failed**, only for a definite refusal, so a send again cannot make two: an HTTP status that
  Postmark documents as a refusal: 401 (no or wrong token), 404, 413 (over the size limit), 415
  (missing headers), 422 (a bad request, with an `ErrorCode` such as 300) except `ErrorCode`
  406, 429 (too fast); a 503 with `ErrorCode` 100 ("The Postmark API is offline for
  maintenance"); or no connection made, so no byte of the request was sent (httpx
  `ConnectError`, `ConnectTimeout`, `PoolTimeout`: "Failed to establish a connection", "Timed out
  while connecting to the host", "Timed out waiting to acquire a connection from the pool"). A
  failed line is tried again at the next hourly run that Monday, as the digest's is. (Postmark,
  "API overview", HTTP response codes and API error codes, read 31 Dec 2026; httpx, "Exceptions",
  read 31 Dec 2026.)

  For a stall before the connection is made (a DNS lookup, a TCP connect or a TLS handshake that
  never answers) to end as `ConnectTimeout` rather than as our 8-second limit, the production
  client's timeouts are `httpx.Timeout(10.0, connect=2.0, pool=2.0)` (`email.TIMEOUT`): connect,
  "the maximum amount of time to wait until a socket connection to the requested host is
  established", and pool, "the maximum duration to wait for acquiring a connection from the
  connection pool"; read and write stay at 10, so once the request is written our limit decides,
  and the outcome is unknown either way (httpx, "Timeouts", no page date, read 31 Dec 2026). The
  locked httpcore (1.0.9) gives the connect limit twice: to the TCP connect, DNS lookup included,
  and again to the TLS handshake (`httpcore/_async/connection.py` lines 108, 124 and 150-156). So
  the longest wait before a refusal is 2 x connect + pool = 6 seconds, 2 inside our 8
  (`test_rev_ac1_the_longest_refusal_ends_inside_our_limit`). A single number (`timeout=10`) sets
  all four, which let our limit fire first on a stalled handshake; so did connect at 3 (3 + 3 +
  3 = 9). Every Postmark email gets these limits; those sent with `deliver` get the same
  `EmailError` on a hang, only sooner.
  `test_rev_ac1_a_connection_that_hangs_is_refused_and_sent_at_the_next_run` shows it on a real
  socket that accepts and never answers.

  The TLS context is made once, when `notifications.email` loads (`email.SSL_CONTEXT =
  httpx.create_ssl_context()`, what httpx 0.29.0 makes for `verify=True`: the certifi bundle, or
  `SSL_CERT_FILE` / `SSL_CERT_DIR` when set), and every client gets it as `verify=`: each new
  client otherwise made its own and loaded the certificate bundle inside the 8 seconds. httpx
  documents a context passed as `verify=` ("SSL", no page date, read 31 Dec 2026: `client =
  httpx.Client(verify=ctx)`, "This SSL context is equivalent to the default `verify=True`"); that
  page does not discuss sharing one context between clients, and Python's does: "SSLContext is
  designed to be shared and used by multiple connections. Thus, it is thread-safe as long as it is
  not reconfigured after being used by a connection" (Python, `ssl`, read 31 Dec 2026). httpcore
  sets the context's ALPN list at each connection, the same `["http/1.1"]` every time, since this
  client never asks for HTTP/2. `test_rev_ac1_every_send_uses_the_one_tls_context`.
- **inactive**: 422 with `ErrorCode` 406, "Inactive recipient" (Postmark, "API overview"):
  "You tried to send to a recipient that has been marked as inactive. Inactive recipients are
  ones that have generated a hard bounce, a spam complaint, or a manual suppression" (Postmark,
  "Templates API", batch example, read 31 Dec 2026). The address stays inactive until someone
  reactivates it in Postmark (the Suppressions tab or the Suppressions API; a spam complaint only
  through Postmark's support), and "this will only allow for sending new messages to this
  recipient again" (Postmark, "An address has been marked as inactive. How can I reactivate
  it?", updated 2 Dec 2026, read 31 Dec 2026). So the line is `skipped` with the error
  "inactive recipient: ...", never tried again that week, and in later weeks the workspace's line
  for that same address is claimed `skipped` ("inactive recipient: Postmark refused this address
  before") with no call to Postmark, until the person's address changes or staff clear the note
  after reactivating the address (docs/11g RB-12, step 6).
- **unknown**, for everything else: our 8-second limit, a read timeout, a read or write error or a
  connection lost after the request was written, a protocol error, and any 5xx or status Postmark
  does not document as a refusal. Of a 500 Postmark says "In most cases the message is lost
  during the process", which is not every case. The line stays `sending`, with the error noted
  ("outcome unknown: ..."), and is **never sent again**. A 400 is in this group: Postmark's
  overview documents no 400 for `/email`, so it is not a known refusal, and as the request is the
  same on every try a send again would most likely get the same answer. The cost is one line that
  waits for a person: RB-12 step 6 says to set it `failed` when Postmark's Activity has no trace
  of it.

Every email that a later run or a job's retry may try again now goes the same way (§8). `deliver`,
where any failure is "failed", stays for the emails nothing sends again.

A line still `sending` `STUCK_AFTER` (15 minutes) after its claim has an unknown outcome: one
send takes at most 8 seconds. Each run on Monday counts the week's such lines and logs a warning
with the count, the week and the workspace id, never an address: `weekly review for tenant <id>:
N email(s) of the week of <date> still 'sending' after 15 minutes: the outcome is unknown, so not
sent again`. That is where staff look for stuck work today (the worker log, docs/11g RB-12, as
for `Stalled job ... queued again`); RB-12 says how to check Postmark's activity for that person
and what to set the line to.

### 2. The page

One email and one app page (`/review`), the same text from the same code (`review.write`):

- Spend last week against the same weekdays of the week before, over complete days only. Each
  connection's newest bill day is still filling, so the review counts up to the day before the
  earliest newest day across the workspace's connections, and says which days are not counted.
  Tax is left out, as in the digest. Completeness is judged per connection (`review.completeness`):
  a connection is late when its newest bill day is more than two days (`LATE_AFTER`) behind the
  newest of any connection, or more than three days behind the workspace's today (its export
  stopped, say, while it is still connected; bills come about a day behind, so the day before
  yesterday is usually the newest). A late connection holds nobody back. Its spend is left out of
  both weeks, so they are compared on the same accounts, and one line names it and its newest
  bill day: "AWS account 999988887777 has no bills after Mon 19 Oct, so its spend is left out of
  both weeks." When every connection is late, nothing is compared ("No account's bills are up to
  date, so there is nothing to compare.") and each is named the same way, so a week-old stop never
  reads as "a day or two late". A connection still connected whose bills stopped before the two
  weeks is late the same way, however long ago (`review.NEWEST_BEFORE`, its newest bill day read
  through the `(connection_id, billing_period)` index): named, with the year when it is not the
  week's ("... no bills after Sat 20 Dec 2025 ..."), and left out of the forecast, whose month
  would otherwise count its missing days as no spend. A connection with no bill of its own (a
  member account billed through its management account's export, or one whose first bill has not
  come) has no days to miss: it is not judged. A disconnected connection sends no more bills: it
  is not judged, and its bills still count. Two days lets one provider's bills come a day after
  another's without a line.
- The month-end forecast (`trends.forecast.outlook`) as of that same complete day, with its range,
  from the up-to-date connections only (`leave_out`, threaded through the forecast's queries in
  `ingestion.queries`): a late connection's missing days would otherwise count as no spend and
  pull the forecast down. One line names each one left out: "AWS account 999988887777 has no bills
  after Mon 19 Oct, so it is left out of the forecast." With every connection late there is no
  forecast ("No forecast: no account's bills are up to date."). The Costs page's forecast is
  unchanged.
- Budget alerts (ADR-026): "Not checked" while the check is off for the deployment or could not
  finish, with the reason; never "missing" or "fine" for something not read.
- Credits (`credits.describe`) and, from 90 days before they run out, the cut list
  (`credits.cliff`, CRD AC4): each item with its monthly saving.
- At most five actions (§3), each with the saving, the risk with whether it can be undone, the
  owner (or "no one yet", with a link to choose one), the console steps and checklist, else the
  commands, and links to its page and to the console.
- "Words used in this review": the meaning of every term the page uses (§6).

Money is in each reader's own currency and rate basis (CUR AC5, AC6), as the digest does it
(`fx.view.wording`): a period day by day at each day's rate, monthly figures at today's.
A workspace without bills for the week gets no review, as with the digest.

The first send of a week stores its five recommendation ids (`weekly_review`), so the app's page
shows the same five as the email, each with what happened to it since. Before any send the page
shows the ranking as it is, and stores nothing (a page view decides nothing; a read-only support
session can open it).

### 3. The ranking

Open recommendations (new, assigned, in progress) with a monthly saving above zero, leaving out
alternatives (`primary_of`, the same resource counted once), ordered by:

1. the engine's priority score (saving × confidence × risk × effort weights, PRD FR-REC-04),
   halved when the workspace has marked any recommendation of the same kind (rule) not relevant;
2. then the monthly saving;
3. then the id, so equal ones always come in the same order.

Five at most. The SQL is `review.RANKED`, one statement, with tests for the order, the cap, the
exclusions and ties.

### 4. Dismissals and the ranking

"Not relevant" is the existing `dismissed` status with a reason ("Not relevant (from the weekly
review email)"); no second concept. Its effect:

- the recommendation leaves the list and does not come back by itself: the analysis engine keeps
  a dismissed status when it finds the same thing again (existing behaviour);
- other recommendations of the same kind rank at half their priority in later reviews: one "not
  relevant" says something about the kind as well as the item, but not enough to hide the kind.

Left out: reopening a dismissed recommendation when its saving grows (it would change the engine
for every workspace and every screen), and changing the Recommendations page's own order.

### 5. The email's links

Each open action in an admin's or member's email has two links, "Mark as done" and "Not
relevant". Viewers, who cannot change recommendations, get none, and the email says who can.

Mail scanners open links before people do: Microsoft Defender for Office 365 Safe Links scans
URLs before delivery, rewrites them and checks them again at the click, and "URLs that don't have
a valid reputation are detonated asynchronously in the background" (Microsoft Learn, "Safe Links
in Microsoft Defender for Office 365", read 30 Dec 2026). RFC 8058 §1 says the same of mail
header links ("anti-spam software often fetches all resources in mail header fields
automatically, without any action by the user") and that senders "return landing pages with a
confirmation step" to prevent accidental changes (RFC 8058, read 30 Dec 2026). So:

- a link opens a page in the app (`/review/act`) that asks; opening it, any number of times,
  changes nothing. Only its button changes the recommendation, with a POST;
- the link's secret is the URL's fragment (`#...`), which browsers never send to a server, so no
  access log, proxy or `Referer` carries it; the page takes it out of the address at once and
  sends it in the POST body. RFC 8058 §3.1: the URI "SHOULD include an opaque identifier or
  another hard-to-forge component", and the POST "MUST NOT include cookies, HTTP authorization,
  or any other context information": the page's calls carry no sign-in;
- the token is 64 bytes, base64url without padding: the workspace id, the link's id and 32 random
  bytes, of which only a SHA-256 is stored (as the connect invites, ADR-022). The stored row
  says whose link it is, which recommendation, which action, the week, and its expiry. It is
  single-purpose (one action on one recommendation), one person's, and expires after 7 days;
- it is refused, with the same words whatever the reason, when it is unknown, altered or spelled
  another way, for another workspace (row-level security hides the row), when its person is no
  longer an admin or member there, and in a workspace that requires multi-factor sign-in, where a
  link cannot ask for the second factor (those emails link to the app's page instead). It works
  once (`used_at`), and changes nothing once the recommendation changed in any way after the
  email (marked from the other link, by someone else, or in the app);
- it never signs anyone in and gives nothing else: the answer is the page's words;
- the change is the app's own (`recommendations.routes._apply`): the recommendation's history and
  the audit log record it as the link's person, with the email as the reason. The link and its
  recommendation are locked together, so two clicks take turns and the second sees the first;
- the public routes (`POST /v1/review-link/check`, `/use`) are limited per client address like
  the other public routes, and answer 200 with the page's words whatever the token;
- Postmark rewrites links for click tracking only when asked; the review asks for none
  (`TrackLinks: None`; Postmark, "Tracking links" and "Email API", read 30 Dec 2026), so the
  secret never passes through a tracking redirect;
- nothing logs a token or an email address (tests read the log);
- the fragment stays out of *our* servers only. Safe Links rewrites each link with the full
  original URL inside its own (`https://<DataCenterLocation>.safelinks.protection.outlook.com`),
  and with "Track user clicks" on it stores each click with "The full URL that was clicked on by
  the user" (`UrlClickEvents`), which the recipient's security admins can query for up to 30
  days (90 with an eligible licence); and Postmark keeps each message's content for 45 days by
  default (7 to 365 with its Retention Add-on), where anyone with access to our Postmark account
  can read it (Microsoft Learn, "Complete Safe Links overview for Microsoft Defender for Office
  365", updated 5 Dec 2026; "UrlClickEvents table", updated 14 Dec 2026; "Advanced hunting
  overview", updated 17 Dec 2026; Postmark, "How long are inbound and outbound messages stored in
  Activity?", updated 2 Dec 2026; all read 31 Dec 2026). Single use, 7 days, and the membership
  and multi-factor checks bound what such a copy can do.

Links last `review_links.LINK_DAYS` (7) days; the link page's words take the number from there.
A link row is kept 30 days past its expiry (so it still says "expired"), about 37 days in all,
then the daily `review_link.expire` job deletes it in every workspace, whether or not the review
is on (as `export.expire` does for exports; migration 0094 gives the job's scheduler scope sight
of expired links only). Rows also go with their recommendation, their person and the workspace.

The brief asked for "signed" tokens. These are random secrets kept as hashes instead of a
signature: the app has no signing key today (adding one is an owner secret in every
environment), and single use and "refused after the action was taken" need a stored row anyway.
Every required property holds: unforgeable, single-purpose, per recipient and action, expiring,
refused after access is lost and after use, and never a sign-in.

### 6. Plain words

Every word of the review is in `reporting/review_words.py`. `TERMS` holds each term the review may
use with its meaning, and the page lists the meaning of every term it used. `test_review_words`
reads every rule's titles, console steps and checklists from the rules' source and checks that
each acronym and each word of a list of technical words is inside a match of some term, and
that no word the customer-words standard bans (S45) appears. The app page's own few words are
checked against the same list.

### 7. Accessibility

WCAG 2.2 (W3C Recommendation, 12 Dec 2024, read 30 Dec 2026): one `h1`, a section per part with
`h2`, the actions as an ordered list with `h3` titles (1.3.1, 2.4.6); each link and button says
what it does, and the review page's buttons are described by their action's title (2.4.4); the
link page announces the outcome (`role="status"`, 4.1.3); the existing button and text styles
keep the contrast and target sizes (1.4.3, 2.5.8). After "Mark as done" or "Not relevant" the
pressed button goes, so focus moves to the action's title (on the link page, to the new heading)
rather than falling to the page (2.4.3), and the review page's polite status line says what the
action now is, in the API's words (4.1.3). The E2E suite runs axe on `/review` and on
`/review/act` before and after its button (the E2E server has the switch on; no deployment does).

### 8. Every email that is tried again, at most once (EMAIL-ONCE, 31 Dec 2026)

The review's rule (§1) now holds for every email that a later run, a job's retry or a stalled
job's second run may try again: an `unknown` outcome is never sent again, a certain `failed` is
tried again as before, and a 406 address rests. One helper does it, `notifications.once.send`:

1. **claim**: a short transaction of its own claims the email's line or lines in the email log
   (`notification.status = 'sending'`) and commits before Postmark is called. A line sent, being
   sent or skipped is never claimed again; a failed one is, except for the emails that never
   tried a failure again (`again=False`).
2. `email.attempt` sends it with no database connection held (ADR-029 §8).
3. **record**: another short transaction writes the outcome: `sent`; `failed`; `skipped` with
   `inactive recipient: ...`; or `sending` with `outcome unknown: ...`, never sent again.

A worker that stops between 1 and 3 leaves the line `sending`: that email may be lost, never sent
twice. No migration: 0094 added `sending`.

| Email | What tries it again | How it could go twice before | Now |
| --- | --- | --- | --- |
| Weekly digest (`reporting/digest.py`) | the hourly run on Monday (a failed line is not done), the job's retry (`retry=2`), a stalled job run again | it was sent inside the job's transaction, so a rollback after the sends sent everyone again; an unknown outcome was "failed" and sent again every hour; a 406 address was tried every hour | one person at a time, as the review (`digest.send_due`); the 406 rest is shared with the review (`once.WEEKLY`: one line per person and week) |
| Anomaly alert | the hourly poll (lines not yet sent), the job's retry (`retry=2`), a stalled job | an unknown outcome was "failed"; one currency's email failing set the shared lines `failed`, so every reader got it again each hour; sent before the commit | detection commits first, then the anomalies' lines are claimed once for all its emails (`prepare_alert`, `send_alert`) |
| Budget alert | the hourly evaluation, `retry=2`, a stalled job | as the anomaly alert (the code said so: "sends it again to everyone") | as the anomaly alert, per budget |
| Commitment expiry alert | the alert run after each refresh, the refresh's `retry=1` | an unknown outcome was "failed"; sent before the commit | claimed (`prepare_expiries`, `alert_expiries`) |
| Credits alert | its own outbox (`credit_alert`, hourly with a backoff) | the per-person check read `status = 'sent'` only, so an unknown outcome, or a worker stopped between the send and the record, was sent again | each person's line is claimed; done is every status but `failed` |
| Connection alert | the job's retry (`retry=3`), a stalled job | sent inside the transaction that recorded it; a failure was never tried again | claimed, `again=False` |
| Assignment email | the job's retry (`retry=3`), a stalled job | as the connection alert; with a job queue, the job was queued before the request committed, so it could run first, find no assignment and send nothing | claimed, `again=False`; the email, or its job, goes after the request's commit (`db.after_commit`) |
| Monthly report | the hourly run on its day, `retry=2` | an unknown outcome was "failed"; an admin's `POST /reports/{month}/send` whose answer never came was `failed` too, so the job's next run that day sent it again | claimed per person (`send_each`); the admin's send stays a deliberate send to everyone, but claims each line with the stored report before Postmark is called (`monthly.claim_again`) and records each outcome as the helper does (`attempt`, `once.record`), so the job does not send it again. It never takes a line that is `sending` (the job is sending it, or an earlier send had no clear answer): that email is held back, not sent, and the answer counts it (`heldBack`) with this send's own unknown outcomes, so the Reports page says delivery to them cannot be confirmed instead of "nobody gets it by email"; the `report.sent` audit row records the same two counts (`sentTo`, `heldBack`), no address |
| Stale-rate alert (`fx/stale.py`, staff) | the job raises when nobody got it, and runs again 10 minutes later | an unknown outcome counted as not received | `attempt`; it raises only when every send was a certain refusal (no email log line: staff addresses, no workspace). It has no line to claim, so a stalled job run again (`jobs.recover_stalled`) can still send it to staff again, as before |
| Billing alert (`billing/outbox.py`, staff) | its outbox, every 2 minutes, up to 8 attempts | any error, an unknown outcome included, was tried again | `attempt`: only a certain refusal is tried again; unknown and inactive close the call |

**One email per currency.** An alert goes as one email per reader's currency (PRD v2 CUR AC5), and
its emails share its lines. `once.combine` gives the lines one outcome:

- all sent is `sent`;
- any unknown keeps them `sending`, never sent again and counted as unknown (RB-12 step 6, and
  the staff count below), whatever the others' outcome; when some went, the error says how many
  (`outcome unknown (<n> of <m> sent): ...`);
- some sent and the rest certainly refused is `sent`, with the error `partly sent (<n> of <m>):
  ...`, and the refused readers are not tried again;
- all certainly not accepted is `failed`, and all are tried again, an inactive address among
  them too (Postmark refuses it again, and nothing goes to it);
- all inactive is `skipped`.

When some went and others did not, the worker logs `<what> email <ref>: <n> of <m> sent; the
others are not tried again, so nobody gets it twice` (counts only). So never twice, though not
always once: the refused readers of a partly sent alert never get it. That is accepted before
the pilot; a line per reader, or per currency group, would let them be tried again, and is a
follow-up, since it changes the keys every alert's history uses.

**Inactive addresses.** A 406 line is `skipped` and not tried again. Only the weekly emails, sent
to one address each, rest that address in later weeks; an alert to several addresses is sent at
its next event as usual. docs/11g RB-12 step 6 lifts the rest for both weekly kinds.

**Logs.** Five lines logged the `EmailError` with `%s` (`anomalies/service.py`,
`budgets/service.py`, `commitments/service.py`, `notifications/alerts.py`,
`reporting/digest.py`), as did the assignment email's; Postmark's 406 message lists the inactive
addresses. They are gone: `attempt` logs `<what> email <ref> not sent: <type>`, with Postmark's
`ErrorCode` when it gave one (`email.reason`: `EmailError (ErrorCode 406)`), never its words.
The cost map's staff email (`costmap/deploy_jobs.py`, `_email`) let the `EmailError` escape its
job, and Procrastinate logs a failed job with its traceback (procrastinate 3.12.0
`worker.py`), so the 406 message with the staff address reached the worker log. It now sends
with `deliver`, which never raises and logs the same way.

**Connections held.** Every job above sends with no database connection held. Two routes that
run the alerts in the request when jobs are inline still hold the request's own connection (its
transaction is open) while the helper claims, sends and records with a second one:
`POST /commitments/refresh` (`commitments/routes.py:268`, `alert_expiries`) and the bill reload
(`ingestion/reload.py:1019-1020`, `alert_budgets` and `detect_and_alert`). Inline jobs are for
development and tests only: in staging and production `jobs_mode` must be `queue`
(`platform/settings.py:658` refuses to start otherwise), and there these alerts run in the
worker's jobs. So production is not affected; a `db.release` before them and `db.resume` after
would match ADR-029 §8 inline too.

**Other sends** (whether anything tries them again, and whether one can go twice):

- `costmap/jobs.py:539`, a new build request, to staff: sent after the commit, nobody tries it
  again, the log has the type only. Cannot go twice.
- `costmap/deploy_jobs.py`, `_email`, to staff, from the weekly `catalogue.verify_prices` and
  the daily `catalogue.freshness` jobs: no retry. Changed: it sends with `deliver`, so a refusal
  no longer fails the job, and the log has the type and the `ErrorCode` only (see Logs). A
  stalled job run again after the send can still send it twice (no line to claim: a staff
  email has no workspace). Left: staff only.
- `connectors/handoff.py:375`, a connect invite's outcome: sent once after a conditional update
  that only one transaction makes, which is its claim; no retry. Cannot go twice.
- `fx/stale.py:220` and `billing/outbox.py:292`: changed (the table). A billing alert runner that
  stops after Postmark took it, before the call is closed, sends it again once the 5-minute
  lease ends. Left: a staff alert, at most a few copies.
- `privacy/service.py:244` and `:258`, `privacy/routes.py:302`, the deletion notices: sent by the
  request that made the change, or once by the deletion job (run again, it finds the deletion
  done and sends nothing). Not tried again. The deletion job (`privacy/jobs.py`, `execute`) held
  its second transaction's connection while the notice went; it now sends with none held and
  logs it after.
- Invites, support access and connect invites (`identity/invites.py:153`,
  `support/service.py:198`, `connectors/handoff.py:514`): a person's own action, sent once; asking
  again sends a new one by choice.

**Stuck sends for staff (a design, not built).** A count of the email lines left `sending` past
`STUCK_AFTER` (15 minutes) across every workspace:

- What it shows: per kind, how many lines, in how many workspaces, and the oldest one's age.
  Counts only: no address, no workspace id, no subject.
- How it reads across workspaces: a counts-only function, not a read policy on
  `notification`. A migration adds `notification_stuck_counts(p_minutes integer)`, returning
  `(kind, lines, workspaces, oldest_age)` from one grouped count over `status = 'sending' AND
  created_at < now() - make_interval(mins => greatest(p_minutes, 1))`: at least one minute, so a
  zero, negative or null argument cannot count a send still in flight. It is `SECURITY DEFINER`
  with a fixed `search_path` (`pg_catalog, public, pg_temp`), owned by the table's owner, with
  `EXECUTE` revoked from `PUBLIC` and granted to the app role. FORCE row-level security binds the owner
  too, so the migration adds an owner-only `FOR SELECT TO <owner> USING (true)` policy, as 0037
  (`audit_platform_head`), 0051 (`connect_invite_lookup`) and 0085 (the billing lookups) do. The
  app role gets no new policy: none of its transactions can read another workspace's lines,
  recipients or errors, and the function returns counts only. A read policy such as
  `analytics_read` would instead let any staff analytics transaction read every workspace's
  recipients and errors, with only the route's own query keeping them out.
- Who calls it: a staff route (`GET /v1/admin/analytics/...`, `StaffUser`: the platform-admin
  allowlist, a verified email and an MFA session), as the funnel and the map gate are read.
  `test_rls_lint` needs no new entry (an owner-only policy does not bind the app role; rule 5
  checks the function's fixed `search_path`). Its tests check that the owner-only policy exists
  (`pg_policies`): the test migrations run as a superuser, who bypasses row-level security, so
  without that check a missing policy passes the tests and the function counts nothing in
  production. They also check that the app role still reads no other workspace's line, that the
  answer has no `@`, and that `p_minutes` 0 counts no line claimed this minute.
- JS cost: none. No web page reads `/v1/admin/analytics`; staff read it as they read the funnel
  and the map gate (docs/analytics.md), and RB-12 step 6 would say to read it every Monday. A log
  line (the hourly poll counting across workspaces through `scheduler_read`) costs no JS either,
  but no alert fires on a log line (docs/11g §4.3, "Not covered by an alert yet"), so it is the
  same check by hand with less in it.

Sources for §8 (all read 31 Dec 2026):

- Postmark, "What is an idempotency key?" (support article, updated 2 Dec 2026): "At this time,
  Postmark does not currently support an idempotency key feature".
- Postmark, "Email API" (no page date): one email to at most 50 recipients; no retry or
  de-duplication is documented.
- Postmark, "API overview" (no page date): the HTTP response codes (401, 404, 413, 415, 422,
  429, 500, 503) and the API error codes (100, 300, 406).
- Postmark, "Bulk API" (no page date): "Every recipient on the message is suppressed. This is the
  same condition that returns ErrorCode 406 when you send to a single recipient."
- Postmark, "Suppressions API" (no page date): the reasons (HardBounce, SpamComplaint,
  ManualSuppression); "SpamComplaint suppressions cannot be deleted".
- Postmark, "An address has been marked as inactive. How can I reactivate it?" (support article
  903, updated 2 Dec 2026): reactivating "will only allow for sending new messages".
- httpx, "Exceptions" (no page date): the hierarchy (`ConnectError`, `ConnectTimeout`,
  `PoolTimeout`, `ReadTimeout`, `WriteError`, `RemoteProtocolError`). It does not say which ones
  mean the request went out, so only the three that make no connection count as certain.
- Procrastinate, "Retry a job" (stable docs, no page date): `retry=5` means up to 6 runs, on any
  exception by default.
- Procrastinate, "Retry stalled jobs" (stable docs, no page date): a stalled job is queued again;
  nothing is said about work it already did.
- procrastinate 3.12.0 (the locked version), `worker.py`, `_log_job_outcome`: a job that failed
  with no retry left is logged at ERROR, with `exc_info` (its traceback).
- PostgreSQL 16, "Row Security Policies" (section 5.8): "Table owners normally bypass row security
  as well, though a table owner can choose to be subject to row security with ALTER TABLE ...
  FORCE ROW LEVEL SECURITY"; a policy can be limited to roles (`TO`).
- PostgreSQL 16, "CREATE FUNCTION", "Writing SECURITY DEFINER Functions Safely": `pg_temp` last in
  the function's `search_path`; revoke `EXECUTE` from `PUBLIC` and grant it selectively, in the
  same transaction that creates the function.

## Consequences

- Turning the switch on is an owner decision per deployment (staging first), by the GitHub
  variable and a setup run (§1). Off, nothing changes.
- The digest keeps carrying the cut list while the switch is off (CRD AC4 with REV off).
- The app page adds about 2 KB gzipped (its own lazy chunk) and the nav link about 0.3 KB.

## Left out

- Reopening a dismissed recommendation when its saving grows, and any change to the
  Recommendations page's order (§4).
- A range for each action's saving: no recommendation carries one today, so the review shows the
  single figure.
- A signing key for the tokens (§5).
- The review in the public demo: no demo workspace has the switch on.
- Follow-ups from review round 1, not built here: the percentage change is computed from USD
  sums while the amounts shown are converted day by day, so with rates that vary by day the two
  can disagree slightly; and the rate "as of" day is the UTC date, not the workspace's (both
  inherited from the digest). Dismissals halve their kind's priority whatever their age; a time
  window (for example the last 90 days) is a product decision for later.
- What §8 leaves: the staff emails of the cost map's catalogue jobs, and a billing alert whose
  runner stops after Postmark took it (§8, "Other sends").

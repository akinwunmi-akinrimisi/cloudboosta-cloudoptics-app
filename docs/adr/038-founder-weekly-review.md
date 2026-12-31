# ADR-038: Founder weekly review

Status: Proposed 30 Dec 2026; sending, completeness, link clean-up and accessibility revised
31 Dec 2026 (review round 1); timeouts, inactive addresses, one person at a time, late accounts
in the forecast and the switch's route revised 31 Dec 2026 (review round 2); the longest wait
before a refusal, one TLS context, and accounts whose bills stopped before the two weeks revised
31 Dec 2026 (review round 3).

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
  3 = 9). Every Postmark email gets these limits; the others (sent with `deliver`, or by calling
  the mailer as the alerts and the digest do) get the same `EmailError` on a hang, only sooner,
  and keep their own retries.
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

Every other email keeps `deliver`, where any failure is "failed" and tried again (the digest
does the same today; see Left out).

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
- The digest (and other emails that use `deliver`) still treats an unclear outcome as failed and
  sends again; the review, which promises once, does not.

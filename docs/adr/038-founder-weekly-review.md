# ADR-038: Founder weekly review

Status: Proposed 30 Dec 2026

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

The review claims each person's line (`notification.status = 'sending'`, migration 0094) and
commits before Postmark is called, then writes `sent` or `failed` (ADR-029 §8: no connection
held during the call). A failed send is tried again at the next hourly run that Monday, as the
digest's is; a line left at `sending` (the worker stopped mid-call) is never sent again. At most
once is the choice: Postmark's email API documents no idempotency key (Postmark, "Email API",
read 30 Dec 2026), so a resend after an unknown outcome could duplicate.

### 2. The page

One email and one app page (`/review`), the same text from the same code (`review.write`):

- Spend last week against the same weekdays of the week before, over complete days only. Each
  connection's newest bill day is still filling, so the review counts up to the day before the
  earliest newest day across the workspace's connections, and says which days are not counted.
  Tax is left out, as in the digest.
- The month-end forecast (`trends.forecast.outlook`) as of that same complete day, with its range.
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
- nothing logs a token or an email address (tests read the log).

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
keep the contrast and target sizes (1.4.3, 2.5.8).

## Consequences

- Turning the switch on is an owner decision per deployment (staging first). Off, nothing changes.
- The digest keeps carrying the cut list while the switch is off (CRD AC4 with REV off).
- The app page adds about 2 KB gzipped (its own lazy chunk) and the nav link about 0.3 KB.

## Left out

- Reopening a dismissed recommendation when its saving grows, and any change to the
  Recommendations page's order (§4).
- A range for each action's saving: no recommendation carries one today, so the review shows the
  single figure.
- A signing key for the tokens (§5).
- The review in the public demo: no demo workspace has the switch on.

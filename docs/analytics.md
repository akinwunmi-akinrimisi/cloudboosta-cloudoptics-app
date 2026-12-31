# First-party analytics and the sign-up funnel (SITE-15)

Founder decision (19 Nov 2026): no ads, no pixels, first-party only. This replaces the PostHog
plan in docs/14 §8.4. Nothing on the public site, in the app or in the API sends data to an
analytics vendor; the numbers live in our own PostgreSQL (migration 0038).

## What is collected

**Public site (`apps/site`, `src/scripts/beacon.mjs`).** One small script (about 1.1 KB
gzipped) on every page posts to `POST /api/v1/site/visits`:

| Event | Fields |
|---|---|
| `page_view` | path (no query string), whether it is an entry page, the referring host on an entry page, `utm_source`, `utm_medium`, `utm_campaign`, `utm_content`, `utm_term`, `ref` |
| `cta_click` | the same campaign fields, the path, and the CTA: `start`, `sign_in`, `demo`, `template`, or a link's `data-cta` value |

It sets no cookies, uses no localStorage or sessionStorage, and sends no identifier or
fingerprint. It sends nothing when the browser has Do Not Track or Global Privacy Control on,
on any path under `/demo`, or when the page or an element on it has `data-no-analytics`. A
page can also leave the script out with `<Base noAnalytics>`, and `SITE_ANALYTICS=off` builds
the whole site without it.

**API (`cloudoptics.analytics.site`).** The route is public and limited per client address
(`CLOUDOPTICS_RATE_LIMIT_SITE_PER_MINUTE`, default 120). Bodies over 2 KB are refused before
parsing; every field is validated and capped. It stores one `site_event` row with the time
truncated to the hour. The client address is used only by the rate limiter (as a hash) and the
user agent only to drop crawlers; neither is stored. Requests with `DNT: 1` or `Sec-GPC: 1`,
crawlers, and paths under `/demo`, `/app` or `/api` get the same 204 and are not stored.
Campaign values that look like an email address are dropped. Rows older than 400 days are
deleted by the beacon route itself, now and then.

**Attribution through sign-up.** On an entry page with a campaign (or an outside referrer),
the beacon copies `utm_*`, `ref` (the referring host when there is no campaign) and `landing`
(the landing path) onto this site's own links, so they reach the app's sign-in in the URL. The app
(`apps/web/src/lib/attribution.ts`, shared with SITE-16's sign-in page) keeps them in
sessionStorage for that tab and carries them through the WorkOS round trip as AuthKit state.
`HttpApi.createTenant` sends them once as `attribution` with the first workspace and then
forgets them. The API ignores them when the request carries `DNT: 1` or `Sec-GPC: 1`, and
otherwise cleans them and stores them on the `workspace_created` funnel row. On the site the
first touch wins (links carry the entry page's campaign); in the app the latest campaign seen
in the tab before sign-up wins.

**Server funnel events (`cloudoptics.analytics.funnel`).** Each step is stored once, the first
time it happens, with internal IDs only:

| Event | Recorded when | Once per |
|---|---|---|
| `signup_completed` | a sign-in creates the user (`identity.deps.current_user`) | user |
| `workspace_created` | `POST /v1/tenants`, with the first-touch campaign | workspace |
| `connect_started` | an admin opens the connect link (`POST …/connections/intents`) | workspace |
| `connected` | a validation of any cloud succeeds (healthy or degraded): AWS, Azure, DigitalOcean or Google Cloud | workspace |
| `first_costs` | the first costs are stored: `provisional` (Cost Explorer) or `bills` (CUR) | workspace |
| `first_recommendation` | an analysis run produces at least one recommendation | workspace |

Funnel rows go with the workspace when it is deleted (privacy.deletion `TABLES`).

## How to read the funnel

Staff (platform-admin allowlist, verified email, MFA session) can call:

- `GET /api/v1/admin/analytics/funnel?since=2026-11-01&until=2026-11-30`
- `GET /api/v1/admin/analytics/site?since=…&until=…` (top pages, entry referrers, campaigns,
  CTA clicks; 50 rows each)

Both default to the last 30 days (UTC) and allow at most 400 days.

The funnel answer has:

- `site`: page views, entry-page views (`landings`, a stand-in for visits) and Start-free
  clicks in the window;
- `signups`, and `signupsWithWorkspace` (of those, how many created a workspace);
- `steps`: workspaces **created in the window** and how many of them reached each later step,
  whenever that happened. Recent cohorts are still moving, so compare cohorts of the same age;
- `bySource`: the same per source, next to that source's landings and Start-free clicks.

The source is `utm_source`, else `ref` (on the site, else the referring host), else `direct`.
Sign-ups are not split by source: the campaign is sent with the workspace, not at sign-in.

Read the conversion of each step as the next step's count over the previous one, for example
`connected / connect_started` for "the stack worked once someone opened the link".

The same numbers in SQL, for a session with `SET app.analytics_read = 'on'` (or as the owner):

```sql
-- Workspaces created in November, by source, and how far each got.
WITH cohort AS (
  SELECT tenant_id, coalesce(source, ref, 'direct') AS source
  FROM funnel_event
  WHERE event = 'workspace_created'
    AND occurred_at >= '2026-11-01' AND occurred_at < '2026-12-01'
)
SELECT c.source,
       count(*) FILTER (WHERE f.event = 'workspace_created')    AS workspaces,
       count(*) FILTER (WHERE f.event = 'connect_started')      AS connect_started,
       count(*) FILTER (WHERE f.event = 'connected')            AS connected,
       count(*) FILTER (WHERE f.event = 'first_costs')          AS first_costs,
       count(*) FILTER (WHERE f.event = 'first_recommendation') AS first_recommendation
FROM cohort c JOIN funnel_event f ON f.tenant_id = c.tenant_id
GROUP BY c.source ORDER BY workspaces DESC;

-- Median time from workspace to first costs, in hours.
SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY extract(epoch FROM c.occurred_at - w.occurred_at) / 3600)
FROM funnel_event w JOIN funnel_event c ON c.tenant_id = w.tenant_id AND c.event = 'first_costs'
WHERE w.event = 'workspace_created';
```

## Application map exit gate (stage 5a)

`GET /v1/admin/analytics/map-gate?since=YYYY-MM-DD` (staff with MFA, as the funnel) answers the
PRD v2 stage 5a exit gate: "Partners confirm at least 80% of suggested groups without edits".

- **Score** = suggested applications confirmed without an edit / decided suggestions (founder
  F2, `costmap/gate.py`). A decided suggestion was confirmed (with or without edits) or
  rejected. A merge is an edit: the groups merged away count as rejected, and the group merged
  into is not "without edit". Manual and Shared groups were never suggestions and do not count;
  undecided suggestions do not count. `score` has 4 decimal places (half even); `met` is
  `score >= 0.80`. Both are `null` while nothing is decided.
- **Who counts** (founder S4-F2, 16 Dec 2026): every workspace except Cloudoptics' own and test
  workspaces, listed by id in one setting, `CLOUDOPTICS_MAP_GATE_EXCLUDED_WORKSPACES`
  (comma-separated workspace ids; a wrong id stops the API at start-up). Staff keep the list.
- **Since** filters by the decision time (confirmed or rejected). The gate is measured from the
  cost map stage 4 release: **release date: (owner fills in after PR B deploys)**. Read it with
  `?since=<that date>`.
- **Response:** `confirmedWithoutEdit`, `decided`, `score`, `threshold` (0.80), `met`,
  `workspaces` (with at least one decided suggestion) and `bySignal` (`awsApplication`, `stack`,
  `tag`, `component`). Counts only: no workspace, group or person is named.
- **How it reads across workspaces.** `map_group` has a SELECT-only `analytics_read` policy
  (migration 0059) that needs `app.analytics_read = 'on'`, which only the staff dependency sets,
  after the admin and MFA checks, for that request. Nothing about the gate is shown to customers.

## Design partners (stage 3c)

`/v1/admin/partners` (staff with MFA, as the funnel; ADR-034) lists the design partners with
their activation, the exit gate's "60% connected within 15 minutes" and their actions, and holds
each partner's answers to the six questions (`partner_questions.QUESTIONS`, by number). The
staff pages are `/staff/partners`. The partner kit is `docs/design-partner-kit.md` (for founder
review before use).

- **Who is a partner:** a row in `design_partner` (migration 0087), added by staff by workspace
  id. Its `analytics_read` policy lets staff list the programme; everything else is read one
  workspace at a time in that workspace's scope. The answers need that scope **and** the staff
  analytics scope (`staff_notes`), so a customer's own requests never read them; adding and
  removing a partner need both as well (`staff_add`, `staff_remove`), so a customer's scope
  cannot remove its partner row and, by cascade, the answers.
- **Steps:** the funnel rows above, each with its row id.
- **Connected AWS within 15 minutes** (`analytics/activation.py`; the PRD goals table's "Sign-up
  to first cloud connected", AWS until Phase 7). Start: when the workspace's first member who is
  not staff (the platform-admin list) signed up, `app_user.created_at`, so a workspace staff made
  for a customer starts at the customer's sign-up. End: the first `sync_run` of job type
  `connection.validate` with status `succeeded` for an AWS connection, at its `finished_at` (not
  the funnel's `connected`, which any cloud writes). Within when the whole seconds, rounded up,
  are 900 or less. **Couldn't check**, never a time: no member outside staff yet; AWS healthy with
  no such run; the funnel's `connected` row earlier than every successful validation still on
  record and within the 15 minutes (a first connection whose records are gone; a time within 15
  minutes still stands, and a lost one after the 15 minutes changes nothing); an end before the
  start. **Connected another cloud:** no AWS, another cloud connected; counted as
  not within (`OTHER_CLOUD_IN_SHARE`, the founder's call). **Too soon:** under 15 minutes and no
  AWS yet: not in the share, but not known yet. `share` = within / (within + later + not connected + another cloud), 4
  places half even, `null` with nobody to count.
- **Verdict:** the partners not known yet are the ones that couldn't be checked and the ones too
  soon to tell. Met only if within is at least 60% of the counted partners plus those; not met
  only if within plus those is under 60% of them; otherwise can't tell. The headline gives both
  counts. The gate's other number, at least 8 active partners, is shown beside it and never
  folded in.
- **Actions:** audit rows the workspace's people wrote (`actor_type = 'user'`, and never a
  staff member's account, even when staff are members): recommendations moved to in progress
  or done, and dismissed (one per recommendation), `budget.created`, `alert_settings.updated`,
  `export.created`, `report.sent`, each with its audit ids. The newest such row is the "last
  recorded action".
- **Not measured:** active partners. The app keeps no sign-in or visit times, and adding them
  would be new collection; the founder decides what "active" means for the gate.
- **Audit:** each list writes `partner.listed` in every listed workspace's log; opening a
  partner, adding, removing and each answer write the workspace's log and the platform's. The
  pages read once per opening, every opening (neither keeps a copy once closed), and never
  again on window focus or reconnect; saving an answer does not read the partner again. Answer text is never in an audit row or a
  log line. Who added a partner or recorded an answer is a user id, shown as the email at read
  time ("former staff" once the account is gone).

## Owner actions

1. **Search Console and Bing Webmaster Tools.** Add the property for the production domain in
   each tool, choose the HTML tag method, and set the token at site build time:
   `SITE_GOOGLE_VERIFICATION=<token>` and `SITE_BING_VERIFICATION=<token>` (App Platform build
   environment for the `site` component). The site then emits `google-site-verification` and
   `msvalidate.01` meta tags on every page; without them no tag is emitted. Then submit
   `https://<domain>/sitemap.xml` in both tools.
2. **Rich results and previews.** After deploy, run Google's Rich Results Test on `/`,
   `/how-it-works` and `/security` (FAQPage, SoftwareApplication) and paste a link into
   LinkedIn Post Inspector, Slack and WhatsApp to check the preview card.
3. **Privacy notice.** When counsel's privacy notice is written (SITE-12), describe the site
   analytics as above: first-party, no cookies, no IP address stored, Do Not Track and GPC
   respected. No analytics sub-processor needs listing.
4. **Staff access.** Funnel readers must be on `CLOUDOPTICS_PLATFORM_ADMIN_EMAILS` and sign in
   with MFA.
5. **Exit gate population.** Set `CLOUDOPTICS_MAP_GATE_EXCLUDED_WORKSPACES` on staging and
   production to the ids of Cloudoptics' own and test workspaces (the GitHub secrets
   `MAP_GATE_EXCLUDED_WORKSPACES` and `PRODUCTION_MAP_GATE_EXCLUDED_WORKSPACES`, then each
   environment's setup run; secrets because the run's settings are printed in the public log;
   never the DigitalOcean console, docs/11g RB-18), and record the stage 4 release date above as
   the start of the measurement.
6. **Design partners.** Add each partner's workspace at `/staff/partners`, record the six
   answers there, and decide what counts as an "active partner" for the stage 3c gate.

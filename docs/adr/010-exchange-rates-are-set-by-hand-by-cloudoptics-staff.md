# ADR-010: Exchange rates are set by hand by Cloudoptics staff

**Status:** Decided 22 Oct 2026

## Context

Official and market naira rates diverge, and no feed covers every African currency reliably. Customers need to trust the local figures.

## Decision

Staff set rates in the platform admin console. A commercial feed is shown for reference and used only for a currency that has never had a manual rate; such values are flagged as estimated. Changes over 5% warn, over 10% need a second admin, and a rate older than 3 working days raises an alert.

## Consequences

Local figures are auditable and match what finance teams expect. Someone must own daily updates (open: PRD Q3).

## Alternatives considered

Automatic feed only (wrong for parallel-market currencies); tenant-set rates (possible later).

## Note, 25 Dec 2026: staff access to the rate desk

- Entering a rate (`POST /v1/admin/fx/rates`) needs Cloudoptics staff (`CLOUDOPTICS_PLATFORM_ADMIN_EMAILS`, verified email) signed in with multi-factor authentication, as the other staff routes do. A staff session without MFA gets `401 mfa_required`. Every `/v1/admin` route now depends on one check, `identity.deps.staff_with_mfa`, and a test walks the route table for it, so a staff route added later cannot skip it.
- The rate history (`GET /v1/fx/rates`) names no staff member, to any caller: a manual rate's entrant is "Cloudoptics staff", a feed rate's is null. Who entered a rate stays in the platform audit log (`fx_rate.set`). Migration 0089 removes the clause 0041 added so that every session could read the entrants' user rows. The staff console keeps its own scope (`app.support_console`, 0035 and 0041).

Sources (read 25 Dec 2026):
- OWASP ASVS 4.0.3, V4 Access Control (4.1.3, 4.3.1): https://github.com/OWASP/ASVS/blob/v4.0.3/4.0/en/0x12-V4-Access-Control.md
- OWASP ASVS 4.0.3, V8 Data Protection (8.3.4): https://github.com/OWASP/ASVS/blob/v4.0.3/4.0/en/0x16-V8-Data-Protection.md
- OWASP ASVS 4.0.3, V7 Error Handling and Logging (7.1): https://github.com/OWASP/ASVS/blob/v4.0.3/4.0/en/0x15-V7-Error-Logging.md
- PostgreSQL 16, ALTER POLICY: https://www.postgresql.org/docs/16/sql-alterpolicy.html
- PostgreSQL 16, Row Security Policies: https://www.postgresql.org/docs/16/ddl-rowsecurity.html

## Note, 30 Dec 2026: the stale-rate alert (FR-FX-07) and "days since update" (FR-FX-06)

- **Per currency and basis.** Staleness is judged for each currency and basis (official, market) that has a manual rate in force, because the book reads each basis on its own: a fresh official rate does not hide a stale market rate, whose readers would otherwise lose their rate with no alert.
- **The rate in force.** The rate whose age counts is the manual rate in force today, chosen by the rate lookup's own rule (`fx/service.manual_in_force`, the lookup's query: the newest effective date on or before today, then the newest entry, then the highest id). A rate dated after today (a planned rate, or a typo a year ahead) is not in force yet, so it neither makes an old rate look fresh nor shows as "Up to date"; a basis whose only rates are in the future is not listed until its date (the API counts them, `futureOnly`, and when they are all there is, the page says "Only future-dated rates have been set: none is in force yet"). Age comes from the effective date, not the time of entry: a back-dated entry made after a newer-dated rate does not replace it.
- **Age.** The age is the number of working days, Monday to Friday, after the rate's effective date, up to and including today, both read in Lagos (`Africa/Lagos`, UTC+1 all year). A Friday rate is 1 day old on Monday; a rate dated on a weekend counts from Monday; a rate effective today is 0 days old. Feed rates never count. A rate is **stale** when its age is more than 3, so a Monday rate is fresh on Thursday and stale on Friday. A currency that never had a manual rate is already shown as estimated (FR-FX-02). The rule lives in `fx/stale.py`.
- **Public holidays are not taken out.** A holiday counts as a working day, so a rate set before a holiday is flagged a day early, never late. That errs on the safe side; excluding Nigerian public holidays would need a maintained calendar and is an open question for the owner.
- **The staff page.** `GET /v1/admin/fx/rates` (staff with MFA, `identity.deps.staff_with_mfa`, like every `/v1/admin` route; `Cache-Control: no-store`) lists the rate in force for each currency and basis with `workingDaysSinceUpdate` and `stale`. The staff Exchange rates page (`/staff/rates`, staff only) shows one row per currency and basis, with a "Stale" or "Up to date" badge in words as well as colour. The page computes nothing; the demo answers with the same fields. FR-FX-06 also asks for "who set it": the page deliberately does not name the staff member, as the rate history does not (25 Dec note above, migration 0089); the platform audit log keeps who.
- **The alert.** `fx.stale_alert` is a Procrastinate periodic job at 08:15 Lagos time, Monday to Friday (`cron="15 8 * * 1-5"`, `tzinfo="Africa/Lagos"`; the cron is read in that zone). When at least one rate is stale it emails each recipient separately, listing each stale currency and basis, the rate's effective date and its age in working days, with the staff page's address. It holds no workspace data. With nothing stale, it sends nothing. It uses the existing Postmark mailer (`notifications.email.deliver`), with no database connection held while the email goes.
- **Once per working day.** Procrastinate defers each scheduled time once, whatever the number of workers: the database keeps one row per task, periodic id and time (`procrastinate_periodic_defers`, unique on all three), and a queueing lock (`fx.stale_alert`) keeps a second copy out of the queue. A schedule more than 10 minutes late (no worker running) is skipped, and the next working day's run alerts again while the rate is still stale. The job also does nothing on a Lagos weekend. No migration was needed.
- **One email per recipient.** Postmark refuses a send to an inactive recipient (HTTP 422, error code 406), and its docs do not say whether a send with several recipients, one of them inactive, fails whole. One email each means a bad or suppressed address cannot block the others. If every send fails, the job fails and is tried twice more, 10 minutes apart (`RetryStrategy(max_attempts=2, wait=600)`, that failure only), with no audit row. If some go and some fail, the job succeeds: those sent are not sent again, the failed ones wait for the next working day, and a warning logs how many of how many went.
- **Time limit.** The sends run one after another, each at most 8 s (`notifications.email`), under the job's 5-minute limit. So that a long list cannot be cut off mid-loop with emails sent and no audit row, the loop stops itself after 4 minutes (`SEND_BUDGET_S`), logs a warning with how many were tried, and writes the audit row for what went; those not tried wait for the next working day and nobody is emailed twice. At 8 s a send that is about 30 owners; with a list that long, raise the limit or send in batches. Log lines name the date, counts and the error's type, never an address or the provider's words.
- **Audit.** After the emails, one platform audit row, `fx_rate.stale_alert` (target the Lagos date), records each stale currency and basis with its rate date and age, the number of recipients and the number of emails sent, never an address. It is written in its own short transaction after the sends (the audit chain takes an advisory lock).
- **Recipients.** `CLOUDOPTICS_FX_RATE_OWNER_EMAILS` (comma-separated; the GitHub secret `FX_RATE_OWNER_EMAILS`, production `PRODUCTION_FX_RATE_OWNER_EMAILS`, carried by the setup runs and masked address by address in their logs, docs/11g RB-18); when it is empty, every `CLOUDOPTICS_PLATFORM_ADMIN_EMAILS` address. Addresses are never logged. With neither set, nothing is sent and a warning is logged. The named rate owner and a backup are still open (PRD Q3).
- **Switched off.** `CLOUDOPTICS_FX_STALE_ALERTS` defaults to false, and neither App Platform spec sets it (a test checks both). While it is off the job reads nothing, sends nothing and writes nothing. Staging has a live mail provider and staff addresses, so turning it on is the owner's decision. To switch it on: the GitHub variable `FX_STALE_ALERTS` = `true` in Staging setup's environment (production `PRODUCTION_FX_STALE_ALERTS`), then that environment's setup run; `false` and a run switch it off (docs/11g RB-18, switches). Never in the DigitalOcean console: the next run undoes it.
- **Open: the alert can come after the rate has dropped out.** The book carries a manual rate forward 5 calendar days (FR-FX-04), but the alert waits for more than 3 working days. For a rate set on a Monday the first alert comes 2 days before the rate drops out; for a rate set Tuesday to Friday it comes the morning the rate has already dropped out (from 00:00 UTC that day). ">3 working days" is kept as FR-FX-07 says. The owner's options: alert at more than 2 working days, carry rates forward by working days, or add a "drops out tomorrow" warning.
- **Dates on the desk's day (amended 31 Dec 2026, #257).** A manual rate entered without a date takes today's date in Lagos (`stale.lagos_today`, `fx/routes.set_rate`), and the back-dated check counts from the same day; before, the date was UTC's. Customers' conversions count UTC days, so from 00:00 in Lagos to 00:00 UTC (23:00 to 24:00 UTC) the two days differ. A rate entered in that hour with no date is dated the next day: it is 0 working days old on the desk, and customers keep the previous rate until 00:00 UTC, up to an hour later than before. In that hour a rate given the UTC date is back-dated: without a reason it is refused with 422 (it was 201 before), and the message names the date and Lagos's date (`test_fx_stale.py`).

Sources (read 30 Dec 2026):
- Procrastinate, Launch a task periodically: https://procrastinate.readthedocs.io/en/stable/howto/advanced/cron.html ("Cron expressions are evaluated in UTC", `tzinfo`; "the database is responsible for making sure deferring only happens once per period, even with multiple workers"; "a task that is more than 10 minutes late will not be deferred"). The unique constraint on `procrastinate_periodic_defers (task_name, periodic_id, defer_timestamp)` was read in the installed procrastinate 3.12.0 schema.
- Procrastinate, Retry a task: https://procrastinate.readthedocs.io/en/stable/howto/advanced/retry.html ("Retry 5 times (so 6 attempts total)"; `wait` is seconds before each retry; `retry_exceptions` limits which errors retry).
- Python, zoneinfo: https://docs.python.org/3/library/zoneinfo.html (system data else the `tzdata` package, which the API already depends on; "notably Windows systems, do not have an IANA database available").
- IANA time zone database, `africa`: https://data.iana.org/time-zones/tzdb/africa (Africa/Lagos: WAT, UTC+1 since 1919, no daylight saving rules).
- Postmark, Email API: https://postmarkapp.com/developer/api/email-api (`POST /email`; `To` is "Recipient email addresses comma separated. Max 50 recipients - To, CC, BCC combined"; the batch endpoint "will return a 200-level http status, even when validation for individual messages may fail", so each message's error code must be checked; it says nothing on a single send with one inactive recipient among several).
- Postmark, API overview: https://postmarkapp.com/developer/api/overview (HTTP 422: "Something with the request isn't quite right"; error code 300 "Send validation" covers an invalid address; error code 406 "Inactive recipient").

## References

PRD FR-FX-01, -02, -06, -07; `apps/api/src/cloudoptics/fx/stale.py`, `apps/api/tests/test_fx_stale.py`

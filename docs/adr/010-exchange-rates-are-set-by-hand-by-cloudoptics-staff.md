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

- **Age.** A currency's age is the number of working days, Monday to Friday, after the effective date of its latest manual rate (either basis), up to and including today, both read in Lagos (`Africa/Lagos`, UTC+1 all year). A Friday rate is 1 day old on Monday; a rate dated on a weekend counts from Monday; a rate effective today or later is 0 days old. Feed rates never count. A currency is **stale** when its age is more than 3, so a Monday rate is fresh on Thursday and stale on Friday. Only currencies with at least one manual rate are counted; one that never had one is already shown as estimated (FR-FX-02). The rule lives in `fx/stale.py`.
- **Public holidays are not taken out.** A holiday counts as a working day, so a rate set before a holiday is flagged a day early, never late. That errs on the safe side; excluding Nigerian public holidays would need a maintained calendar and is an open question for the owner.
- **The staff page.** `GET /v1/admin/fx/rates` (staff with MFA, `identity.deps.staff_with_mfa`, like every `/v1/admin` route) lists each currency's latest manual rate with `workingDaysSinceUpdate` and `stale`. The staff Exchange rates page (`/staff/rates`) shows them, with a "Stale" or "Up to date" badge in words as well as colour. The page computes nothing; the demo answers with the same fields.
- **The alert.** `fx.stale_alert` is a Procrastinate periodic job at 08:15 Lagos time, Monday to Friday (`cron="15 8 * * 1-5"`, `tzinfo="Africa/Lagos"`; the cron is read in that zone). When at least one currency is stale it sends one email listing each stale currency, its last rate date and its age in working days, with the staff page's address. It holds no workspace data. With nothing stale, it sends nothing. It uses the existing Postmark mailer (`notifications.email.deliver`), with no database connection held while the email goes.
- **Once per working day.** Procrastinate defers each scheduled time once, whatever the number of workers: the database keeps one row per task, periodic id and time (`procrastinate_periodic_defers`, unique on all three), and a queueing lock (`fx.stale_alert`) keeps a second copy out of the queue. A schedule more than 10 minutes late (no worker running) is skipped, and the next working day's run alerts again while the rate is still stale. The job also does nothing on a Lagos weekend. No migration was needed.
- **Audit.** After the email is accepted, one platform audit row, `fx_rate.stale_alert` (target the Lagos date), records the currencies, their rate dates and ages, and the number of recipients, never their addresses. It is written in its own short transaction after the send (the audit chain takes an advisory lock). If the mailer refuses the email, no audit row is written: the job fails and is tried twice more, 10 minutes apart (`RetryStrategy(max_attempts=2, wait=600)`, mail failures only). The log line names the date and the error's type, never an address.
- **Recipients.** `CLOUDOPTICS_FX_RATE_OWNER_EMAILS` (comma-separated); when it is empty, every `CLOUDOPTICS_PLATFORM_ADMIN_EMAILS` address. Addresses are never logged. With neither set, nothing is sent and a warning is logged. The named rate owner and a backup are still open (PRD Q3).
- **Switched off.** `CLOUDOPTICS_FX_STALE_ALERTS` defaults to false, and neither App Platform spec sets it (a test checks both). While it is off the job reads nothing, sends nothing and writes nothing. Staging has a live mail provider and staff addresses, so turning it on is the owner's decision.

Sources (read 30 Dec 2026):
- Procrastinate, Launch a task periodically: https://procrastinate.readthedocs.io/en/stable/howto/advanced/cron.html ("Cron expressions are evaluated in UTC", `tzinfo`; "the database is responsible for making sure deferring only happens once per period, even with multiple workers"; "a task that is more than 10 minutes late will not be deferred"). The unique constraint on `procrastinate_periodic_defers (task_name, periodic_id, defer_timestamp)` was read in the installed procrastinate 3.12.0 schema.
- Procrastinate, Retry a task: https://procrastinate.readthedocs.io/en/stable/howto/advanced/retry.html ("Retry 5 times (so 6 attempts total)"; `wait` is seconds before each retry; `retry_exceptions` limits which errors retry).
- Python, zoneinfo: https://docs.python.org/3/library/zoneinfo.html (system data else the `tzdata` package, which the API already depends on; "notably Windows systems, do not have an IANA database available").
- IANA time zone database, `africa`: https://data.iana.org/time-zones/tzdb/africa (Africa/Lagos: WAT, UTC+1 since 1919, no daylight saving rules).
- Postmark, Email API: https://postmarkapp.com/developer/api/email-api (`POST /email`; `To` is comma-separated, "Max 50 recipients - To, CC, BCC combined").

## References

PRD FR-FX-01, -02, -06, -07; `apps/api/src/cloudoptics/fx/stale.py`, `apps/api/tests/test_fx_stale.py`

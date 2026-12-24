# ADR-027: Privacy operations: retention purges, account deletion, terms acceptance, return before deletion

**Status:** Accepted 24 Dec 2026 (stage 3a, privacy operations), revised the same day after an independent review (PR #200: one blocker, seven should-fix items, six notes). Every purge is off until the PM sets the periods (docs/legal/decisions-for-pm.md R3-R12). The design decisions in §10 were made by the engineering coordinator; the founder can override any of them.

## Context

The privacy notice and the data processing agreement (DPA) drafted in #191 (ADR-025) describe what we keep and for how long. Several of those promises had no code behind them: the audit log, the email log, invitations and sign-up sources were never deleted (R4, R8, R11, R12); a person could not delete their account (R5); rate-limit counters stored an unsalted SHA-256 of the IP address, which can be reversed for IPv4 by trying every address, and were cleaned only when traffic ran the clean-up (R7); nobody accepted the terms at sign-up; and an admin who deleted a workspace could not take its data away in one step during the grace period (DPA, UK GDPR Art 28(3)(g)). This ADR is the code that makes the notice and the DPA true.

The first version took retention periods from settings and passed them to database functions. The review showed that the app role could then call those functions itself with any period, purge the audit log of everything older than 30 days and forge a purge anchor (blocker B1). This version moves every period into the database.

## Decision

### 1. Keys derived from one root (review S5, N4)

- `cloudoptics.platform.keys` derives every key with the NIST SP 800-108r1 counter-mode KDF, HMAC-SHA256 as the PRF, one 256-bit block: `K = HMAC(root, [1]₃₂ || Label || 0x00 || Context || [256]₃₂)`. Each use has its own label: `cloudoptics rate-limit pseudonym v1` (Context: the UTC date) and `cloudoptics deleted sign-in subject v1` (empty Context).
- The root is `CLOUDOPTICS_RATE_LIMIT_KEY` when set (at least 32 bytes). Otherwise it is **`CLOUDOPTICS_LOCAL_DATA_KEY`**, which settings already require in staging and production (they refuse the published development key there unless KMS is required); its text is the HMAC key. Only local, test and demo runs fall back to a random key per process. Staging with neither (KMS mode keeps the development data key) logs one warning and uses a random key; **production refuses to start** (`Settings._guard_production`).
- A known-answer test checks the derivation against values computed outside Python with Node's `crypto` and OpenSSL (the command is in `tests/test_rate_limit_pseudonyms.py`).

### 2. Retention policy lives in the database (review B1, N2)

- Migration 0079 creates `retention_policy`: one row per data class with `enabled` (default false), `period_days` and `dry_run` (default true). It is seeded with every class off and in dry run. The app role may only `SELECT` it; only the owner can write it, which in practice means **a reviewed migration**. CHECK constraints set a floor (and for three classes a ceiling):

| Class | Decision | Seeded | Floor | Ceiling | Why this floor |
|---|---|---|---|---|---|
| `audit` | R4 | 365 | 365 | none | docs/09 §2.4: "at least 12 months online". The function also refuses less than 365 days on its own |
| `accounts` | R5 | 30 | 30 | none | The recommended R5 period. Erasure cannot be undone, and a person who opens a monthly report once a month must not lose their account between visits |
| `email_log` | R8 | 90 | 30 | none | Questions such as "was the alert sent?" come within about a month; Postmark keeps its own copies 45 days by default (R9), so ours going sooner adds little |
| `invites`, `connect_invites` | R11 | 30 | 7 | none | Counted from use, revocation or expiry; 7 days is the links' own lifetime (`INVITE_DAYS`), so someone can still ask why a link stopped working |
| `signups` | R12 | 396 | 30 | none | A month of first-touch attribution, the shortest period a monthly funnel report can use |
| `site_visits` | R6 | 400 | 30 | 400 | 400 is the fixed expiry already in `analytics/site.py`; the policy can only shorten it |
| `exports` | R3 | 7 | 1 | 7 | 7 is `exports/service.py` `KEEP_DAYS`; the policy can only shorten it |
| `metrics` | R3 | 40 | 32 | 40 | 32 is the metrics puller's `WINDOW_DAYS` (it reads back that far); 40 is its `KEEP_DAYS` |

- The purge functions read the period and the switch from the table and take no period from the caller: `retention_purge(class, apply)`, `retention_account_candidates(keep, limit)`, `retention_erase_account(user, keep, hash)`, `audit_retention_chains()` and `audit_purge(tenant, apply)`. A disabled class does nothing (`disabled`, no rows read). A class in dry run only counts, whatever the caller asks (`apply AND NOT dry_run`). No function takes a period or a cutoff from the caller: the first version's signatures do not exist (a call fails with `UndefinedFunction`, tested).
- The app keeps a second switch, `CLOUDOPTICS_RETENTION_PURGE_ENABLED` (default off), and `CLOUDOPTICS_RETENTION_PURGE_DRY_RUN` (default on): the daily task `privacy:retention.run` (02:41 UTC) does nothing unless the setting is on, and with dry run on it only counts. A purge runs only when both the table and the setting allow it.
- An entry exactly as old as the period is kept; anything older goes (`< now() - period`). Metrics are daily rows: a day is kept while it is on or after the cutoff's UTC date. Invitations end when they are accepted, revoked or expire, whichever is first (`LEAST(...)`). Sign-up sources (R12) become totals: the funnel row stays and its person and campaign fields are cleared.
- Each class runs in its own transaction and its own `try`: one failing class is logged (exception type only) and the others still run (review N6). Each log line carries the decision id, period, cutoff, count, dry run or not, and ids only.

### 3. The audit purge writes its own anchor (review B1)

- `audit_purge(tenant, apply)` takes the chain's advisory lock, finds the oldest unbroken stretch of entries older than the period, and, unless it is a dry run, appends the `audit.purged` anchor itself: `after` holds `throughId`, `throughHash`, `count`, `totalPurged` and `olderThan`, and `row_hash = sha256(prev_hash || canonical)` is computed in SQL over the same canonical JSON that `cloudoptics.audit.log` uses (`json.dumps(sort_keys=True, separators=(",", ":"))`, times as Python's `isoformat()` in UTC). It then deletes the stretch and checks that it deleted exactly `count` rows. The Python side first verifies the chain: a chain that does not verify is not purged.
- A restrictive policy, `audit_no_forged_anchor` (`AS RESTRICTIVE FOR INSERT TO cloudoptics_app WITH CHECK (action <> 'audit.purged')`), stops the app role from writing an anchor itself, whatever other policy allows the insert. `verify_chain` starts from the newest anchor as before.

### 4. Deleting an account (R5; UK GDPR Art 17; review S1, S2, S3)

- `DELETE /v1/me` with the person's email typed (`422 confirmation_mismatch` otherwise). The last-admin rule, exports and memberships are as before (`409 last_admin`, `member.left` in each workspace's log).
- **Outbox (S1).** `app_user_erase_self(hash)` blanks the account and, in the same transaction, inserts a row in `account_provider_outbox` with the old sign-in ID. After the commit a Procrastinate job (`privacy:account.sign_in_delete`, deferred with a queueing lock per row) calls WorkOS `DELETE /user_management/users/{id}` with no transaction open and no row lock held: the row is claimed first (a 10-minute lease), the call made, then the row settled in a new transaction. Success or 404 removes the row and writes `account.sign_in_deleted`; anything else records the error type (at most 100 characters) and backs off (1 minute × 2^attempts, at most a day); the job's retry strategy also retries `ProviderError` (8 attempts, exponential wait). A sweep every 10 minutes (`privacy:account.sign_in_sweep`) queues every due row, so a crash between the commit and the job is recovered. WorkOS failing no longer undoes the person's erasure: the response is `204` and the platform audit entry records `signIn: queued`.
- **Stale tokens (S2).** The tombstone keeps `deleted_subject_hash = HMAC(K_deleted, old sign-in ID)` (§1) and `deleted_at`. `app_user_sign_in` refuses a token for that subject whose `iat` is before `deleted_at`, or that has no `iat`: `401 account_deleted` with `WWW-Authenticate: Bearer error="invalid_token"`. This runs in the database on every request, so a profile cached in another process cannot bring the account back. A token issued after the deletion signs in as a new, empty account.
- **Emails (S3).** New audit entries record ids and counts, never email addresses (`invite.created`, `invite.revoked`, `member.joined`, connect invitations, report and budget recipients). On deletion the person's invitations go: those they accepted and those addressed to their email. The pages and the dialog say that audit entries written by earlier versions and our record of emails sent may still hold the address until their own period ends.
- Idle accounts (R5): accounts in no workspace whose `last_seen_at` is older than the `accounts` period are erased the same way by the retention run, at most 200 a run; staff (`platform_admin_emails`) never.

### 5. Terms acceptance (off: `CLOUDOPTICS_TERMS_ACCEPTANCE_REQUIRED=false`; review S4, N1)

- As before: a person who has not accepted the current version gets `403 terms_not_accepted`, `GET /v1/me` returns `termsToAccept`, acceptance writes `terms.accepted`, a stale version gets `409`.
- **Exempt (S4):** routes without a signed-in person (`/healthz`, `/readyz`, `/v1/cfn/callback`, `/v1/site`, the connect-invite guest session, sign-in configuration, consent callbacks); `/v1/me` (read, change, delete) and `POST /v1/me/terms`; every `/v1/admin/*` route; and platform admins on any route. One test lists every exempt route and fails when a route is added or removed.
- **Switches move together (N1):** `legal-pages.test.mjs` fails if `infra/digitalocean/app.yaml` publishes the terms as in force (`SITE_LEGAL_PAGES` and `SITE_LEGAL_APPROVED` on) without the `api` service asking for them (`CLOUDOPTICS_TERMS_ACCEPTANCE_REQUIRED` true, read the way pydantic reads a bool) or the reverse, or if `CLOUDOPTICS_TERMS_VERSION` differs from the date in force (D15). The terms page now says "From the date these terms come into force (D15), Cloudoptics asks each person to accept them".

### 6. Owner policies open only inside the functions (review S6)

- FORCE ROW LEVEL SECURITY binds the owner on the managed cluster, so 0079 adds policies `TO` the owner (`*_owner_retention`, `membership_owner_read`, `audit_owner_read`, `audit_owner_purge`, `audit_owner_anchor`). Each requires `current_setting('app.retention', true) = 'on'`.
- The review asked for `SET app.retention = 'on'` on each function. PostgreSQL refuses that clause for a custom parameter unless the function's creator is a superuser or holds `SET` on the parameter (`guc.c`, `validate_option_array_item`; tried on PostgreSQL 16.14: `permission denied to set parameter "app.retention"`), and the managed cluster's owner is neither. Each function therefore calls `set_config('app.retention', 'on', true)` before its first statement on those tables and puts back the previous value before it returns; an error ends the transaction or subtransaction, which undoes the setting too. An ad-hoc `DELETE` run as the owner removes nothing, even in the same transaction right after a function call (tested).
- This guards against mistakes, not against the owner: whoever holds the owner's password can set the parameter or alter the table.

### 7. Return before deletion (DPA; UK GDPR Art 28(3)(g); review S7)

- While a workspace waits for deletion, an admin can `POST /v1/tenants/{t}/deletion/export`. It exports, as CSV: the whole cost history by service, account and region (by day, or by month for any 400-day window over the 1,000,000-row cap), every recommendation with its alternatives, the anomalies of the last 400 days and the budgets. The DPA and the Danger zone now say exactly that, and that the rest (resource inventory, cost map, connections, commitments, members, audit log) is sent on request within D23 days (a new blank for the PM).

### 8. Rate-limit pseudonyms (on now: a correctness fix)

- The key for an IP address (a /64 for IPv6) or a sign-in ID is `HMAC-SHA256(day_key, kind || 0x00 || value)`, cut to 32 hex characters, `day_key` from §1 with the UTC date. A key from yesterday cannot be linked to today's. The scheduled task `platform:ratelimit.purge` (every 5 minutes) deletes ended counters whatever the traffic; a counter lives at most its 60-second window plus 5 minutes.

### 9. Account deletion has no switch (review N5)

- UK GDPR Art 17 gives the right to erasure now, so account deletion is the one exception to "every new feature is off by default". The dialog makes the person type their email address before the button works, and the API checks it again. There is no fresh sign-in step: OWASP ASVS 5.0 V7.5.1 (level 2) asks for re-authentication before changing sensitive account attributes such as the email address or MFA, and no requirement names account deletion; V7.4.2 (level 1, end sessions when an account is deleted) is met by §4's refusal of older tokens.

### 10. Decisions recorded for the founder (can be overridden)

1. Retention periods and switches live in `retention_policy`; changing them is a reviewed migration, not a setting (§2).
2. The floors and ceilings in §2's table.
3. The app keeps its own switch and dry run as a second gate (§2).
4. Deleting the sign-in at WorkOS runs from an outbox, after the erasure commits (§4).
5. Tokens issued before a deletion are refused through a keyed hash on the tombstone; a later sign-in may create a new account (§4).
6. Audit entries record ids, not email addresses; old entries are not rewritten (the hash chain covers them) (§4).
7. Admin routes and platform admins are exempt from the terms gate (§5).
8. Without `CLOUDOPTICS_RATE_LIMIT_KEY` the keys come from `CLOUDOPTICS_LOCAL_DATA_KEY`; production refuses to start with neither (§1).
9. Owner policies open only inside the functions, through `app.retention` (§6).
10. Account deletion is always on, with a typed confirmation and no fresh sign-in (§9).
11. What the export leaves out is sent on request within D23 days (§7).

## Consequences

- PM decisions still open: every period (R3-R12) and D23; until then nothing is deleted. With purges on, R4's 12 months contradicts docs/09 §2.4's "3 years archived": there is no archive, so a purged entry is gone except from backups.
- Owner actions: set `CLOUDOPTICS_RATE_LIMIT_KEY` (32+ random bytes) in staging and production, so that the data key does not serve two purposes (NIST SP 800-57 Part 1 Rev. 5 §5.2: "In general, a single key shall be used for only one purpose"). Do it while `account_provider_outbox` is empty: tombstone hashes made under the old root stop matching, so a token issued before such a deletion would be accepted again until it expires.
- Switching a purge on: a migration that updates `retention_policy` (rows on, still dry run), `CLOUDOPTICS_RETENTION_PURGE_ENABLED=true`, read a day of counts, then a migration that sets `dry_run` false. The pages quote the migration (`apps/site/src/data/legal.json`), so `legal-pages.test.mjs` fails until they are rewritten in the same pull request.
- An erased person's past audit entries keep their IP address and browser, and entries written before this change may hold their email address (ADR-015: the chain is not rewritten).
- A workspace with more than about 7 years of cost history needs more than the 10 exports an hour (`429`); none exists yet.

## Sources (read 24 Dec 2026)

- UK GDPR Art 5, 17, 25, 28, 32: https://www.legislation.gov.uk/eur/2016/679/article/5, /article/17, /article/25, /article/28, /article/32
- RFC 2104, HMAC: https://www.rfc-editor.org/rfc/rfc2104
- NIST SP 800-108r1-upd1, §4.1 KDF in counter mode: https://csrc.nist.gov/pubs/sp/800/108/r1/upd1/final
- NIST SP 800-107 Rev. 1 (being withdrawn): https://csrc.nist.gov/pubs/sp/800/107/r1/final
- NIST SP 800-57 Part 1 Rev. 5, §5.2 Key Usage: https://csrc.nist.gov/pubs/sp/800/57/pt1/r5/final
- RFC 7519 §4.1.6 (`iat`, optional): https://www.rfc-editor.org/rfc/rfc7519#section-4.1.6; RFC 6750 §3.1 (`invalid_token`): https://www.rfc-editor.org/rfc/rfc6750#section-3.1
- OWASP ASVS 5.0.0: V7 Session Management (7.4.2, 7.5.1, 7.5.3), V11, V14, V16: https://github.com/OWASP/ASVS/tree/v5.0.0/5.0/en
- WorkOS, Delete a user ("Permanently deletes a user ... It cannot be undone"): https://workos.com/docs/reference/authkit/user/delete; workos-python SDK: https://github.com/workos/workos-python
- Transactional outbox: https://microservices.io/patterns/data/transactional-outbox.html
- Procrastinate: retry https://procrastinate.readthedocs.io/en/stable/howto/advanced/retry.html, defer and `schedule_in` https://procrastinate.readthedocs.io/en/stable/howto/basics/defer.html, queueing locks https://procrastinate.readthedocs.io/en/stable/howto/advanced/queueing_locks.html, periodic tasks https://procrastinate.readthedocs.io/en/stable/howto/advanced/cron.html
- PostgreSQL 16: CREATE POLICY (restrictive policies) https://www.postgresql.org/docs/16/sql-createpolicy.html; Row Security Policies https://www.postgresql.org/docs/16/ddl-rowsecurity.html; CREATE FUNCTION (`SET` clause) https://www.postgresql.org/docs/16/sql-createfunction.html; `set_config`, `current_setting` https://www.postgresql.org/docs/16/functions-admin.html; customized options https://www.postgresql.org/docs/16/runtime-config-custom.html; `sha256`, `convert_to` https://www.postgresql.org/docs/16/functions-binarystring.html; `guc.c` (REL_16_STABLE, `validate_option_array_item`) https://github.com/postgres/postgres/blob/REL_16_STABLE/src/backend/utils/misc/guc.c
- Python `datetime.isoformat` https://docs.python.org/3/library/datetime.html#datetime.datetime.isoformat and `json.dumps` https://docs.python.org/3/library/json.html#json.dumps
- Node.js `crypto` Hmac: https://nodejs.org/api/crypto.html#class-hmac
- Pydantic, booleans in lax mode: https://pydantic.dev/docs/validation/latest/api/pydantic/standard_library_types/
- ICO pseudonymisation and right to erasure pages: couldn't check (403 to our fetch); the legislation above was used instead.

## Where the docs disagree with the code, the review or the plan

- The review asked for `SET app.retention = 'on'` on each function; PostgreSQL refuses that clause to a creator who is not a superuser (§6). The functions call `set_config` and restore the value instead. The CREATE FUNCTION page documents the clause but not this restriction; the source code does.
- WorkOS documents the delete endpoint but no response; the workos-python SDK's tests answer 204. The code accepts any 2xx and treats 404 as already deleted.
- RFC 7519 makes `iat` optional; a token without one is treated as issued before the deletion.
- OWASP ASVS 5.0 has no requirement that names account deletion for re-authentication (§9).
- Using `CLOUDOPTICS_LOCAL_DATA_KEY` (an AES-GCM key) also as the KDF root departs from NIST SP 800-57 Part 1 Rev. 5 §5.2 (one key, one purpose). This was the review's instruction for staging and production when the rate-limit key is unset; the labels keep the derived keys apart, and setting `CLOUDOPTICS_RATE_LIMIT_KEY` removes the overlap (owner action).
- ADR-015 said the audit log is kept "unchanged"; this ADR amends it (old entries removed behind an anchor).
- docs/09 §2.4 plans the audit log 12 months online and 3 years archived; there is no archive.
- Decision R5 recommends deletion 30 days after a person leaves their last workspace; the code measures 30 days without a workspace and without a request (`last_seen_at`).
- The first version of this ADR said the export holds "every day of costs"; windows over the row cap are monthly (§7).

## Alternatives

- **Periods in settings, passed to the functions.** Rejected after review: the app role could call the functions with any period (B1).
- **Call WorkOS inside the erasure transaction.** Rejected after review: it held row locks during an HTTP call, and a WorkOS failure undid the person's erasure (S1).
- **Delete the `app_user` row.** Rejected: audit entries name the actor by ID inside their hash; a tombstone keeps every link valid and leads to no one.
- **A salted hash with a stored, rotating salt.** Rejected: HMAC with a key derived per day from one secret needs no storage and no rotation job.
- **Re-hash the audit chain after a purge, or rewrite old entries to remove emails.** Rejected: rewriting kept entries destroys the evidence that they were never changed.
- **Delete sign-up rows (R12) instead of clearing their fields.** Rejected: the funnel would count a workspace's steps again.

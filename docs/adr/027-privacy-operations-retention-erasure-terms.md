# ADR-027: Privacy operations: retention purges, account deletion, terms acceptance, return before deletion

**Status:** Accepted 24 Dec 2026 (stage 3a, privacy operations), revised the same day after an independent review (PR #200: one blocker, seven should-fix items, six notes). Every purge is off until the PM sets the periods (docs/legal/decisions-for-pm.md R3-R12). The design decisions in §10 were made by the engineering coordinator; the founder can override any of them.

## Context

The privacy notice and the data processing agreement (DPA) drafted in #191 (ADR-025) describe what we keep and for how long. Several of those promises had no code behind them: the audit log, the email log, invitations and sign-up sources were never deleted (R4, R8, R11, R12); a person could not delete their account (R5); rate-limit counters stored an unsalted SHA-256 of the IP address, which can be reversed for IPv4 by trying every address, and were cleaned only when traffic ran the clean-up (R7); nobody accepted the terms at sign-up; and an admin who deleted a workspace could not take its data away in one step during the grace period (DPA, UK GDPR Art 28(3)(g)). This ADR is the code that makes the notice and the DPA true.

The first version took retention periods from settings and passed them to database functions. The review showed that the app role could then call those functions itself with any period, purge the audit log of everything older than 30 days and forge a purge anchor (blocker B1). This version moves every period into the database.

## Decision

### 1. Keys derived from one root (review S5, N4)

- `cloudoptics.platform.keys` derives every key with the NIST SP 800-108r1 counter-mode KDF, HMAC-SHA256 as the PRF, one 256-bit block: `K = HMAC(root, [1]₃₂ || Label || 0x00 || Context || [256]₃₂)`. Each use has its own label: `cloudoptics rate-limit pseudonym v1` (Context: the UTC date) and `cloudoptics deleted sign-in subject v1` (empty Context).
- The root is `CLOUDOPTICS_RATE_LIMIT_KEY` (at least 32 bytes). **Production refuses to start without it** (`Settings.require_identity_settings`, called by the API and the worker; review of 8ba00d3, item 6): NIST SP 800-108r1-upd1 §5 says key-derivation keys "shall not be used for any purpose other than key derivation", so production never derives from the AES data key. Outside production, without it, the root is `CLOUDOPTICS_LOCAL_DATA_KEY` (not the published development key; staging logs a warning once), or else a random key per process (staging logs a warning once).
- Changing the root (setting `CLOUDOPTICS_RATE_LIMIT_KEY` where the data key was the root, rotating either, a restart with a per-process key) changes every derived key. Rate-limit counters only restart their minute, but the hashes on tombstones stop matching: those accounts' tokens are no longer refused, and a token for a deletion still pending at the provider would create a new account with the person's email. Change the root only while `account_provider_outbox` is empty and the `sign_in_hashes` period has passed since the newest confirmation (docs/11g RB-14).
- A known-answer test checks the derivation against values computed outside Python with Node's `crypto` and OpenSSL (the command is in `tests/test_rate_limit_pseudonyms.py`).

### 2. Retention policy lives in the database (review B1, N2)

- Migration 0079 creates `retention_policy`: one row per data class with `enabled` (default false), `period_days` and `dry_run` (default true). It is seeded with every class off and in dry run. The app role may only `SELECT` it; only the owner can write it, which in practice means **a reviewed migration**. CHECK constraints set a floor (and for three classes a ceiling):

| Class | Decision | Seeded | Floor | Ceiling | Why this floor |
|---|---|---|---|---|---|
| `audit` | R4 | 365 | 365 | none | docs/09 §2.4: "at least 12 months online". The function also refuses less than 365 days on its own |
| `accounts` | R5 | 30 | 30 | none | The recommended R5 period. Erasure cannot be undone, and a person who opens a monthly report once a month must not lose their account between visits |
| `sign_in_hashes` | R5 | 30 | 1 | none | Counted from the provider's confirmation that the sign-in is deleted (`sign_in_deleted_at`). The period must be at least the longest session the provider allows (WorkOS: the maximum session length set in its dashboard, which its docs give no default for); the floor covers access tokens already issued (our development tokens last 8 hours) |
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
- A restrictive policy, `audit_no_forged_anchor` (`AS RESTRICTIVE FOR INSERT TO cloudoptics_app`), stops the app role from writing an anchor itself, whatever other policy allows the insert. It compares the action in lower case with everything but letters and dots removed (`regexp_replace(lower(action), '[^a-z.]', '', 'g') NOT LIKE 'audit.purged%'`), so `'audit.purged '`, `'Audit.Purged'` and the like are refused too (review item 7). `verify_chain` starts from the newest anchor as before.
- **Accepted (review item 7):** the "verify before purging" gate is in Python (`cloudoptics.audit.log.purge`), not inside `audit_purge()`. Verifying in SQL would mean rebuilding Python's canonical JSON of arbitrary `jsonb` values in SQL (`jsonb::text` puts spaces after separators and escapes differently), a second implementation that could drift from the first. The app role reaches `audit_purge()` only through the retention job, which verifies first; the owner can call it directly, and the owner can already alter the table (§6).

### 4. Deleting an account (R5; UK GDPR Art 17; review S1, S2, S3)

- `DELETE /v1/me` with the person's email typed (`422 confirmation_mismatch` otherwise). The last-admin rule, exports and memberships are as before (`409 last_admin`, `member.left` in each workspace's log).
- **Outbox (S1).** `app_user_erase_self(hash)` blanks the account and, in the same transaction, inserts a row in `account_provider_outbox` with the old sign-in ID. After the commit a Procrastinate job (`privacy:account.sign_in_delete`, deferred with a queueing lock per row) calls WorkOS `DELETE /user_management/users/{id}` with no transaction open and no row lock held: the row is claimed first (a 10-minute lease; only a row that is due, review item 7), the call made, then the row settled in a new transaction. Success or 404 removes the row, records `app_user.sign_in_deleted_at` and writes `account.sign_in_deleted`; anything else records the error type (at most 100 characters) and backs off (1 minute × 2^attempts, at most a day). The job makes one try and has no Procrastinate retry (a retry seconds later would find the row still backing off); a sweep every 10 minutes (`privacy:account.sign_in_sweep`) queues every due row, so failures and a crash between the commit and the job are both recovered. WorkOS failing does not undo the person's erasure: the response is `204` and the platform audit entry records `signIn: queued`.
- **Owner step (review item 2).** Without the WorkOS API (another OIDC provider, a sign-in ID that is not a WorkOS user, no API key) the job cannot delete the sign-in. The outbox row is then the only record of which provider user to delete, so it is not settled: it keeps `last_error = 'owner_step'` and its next try waits 7 days (a key set meanwhile lets the job finish it). An owner deletes the user in the provider's console and runs `python -m cloudoptics.identity.account_cli sign-in-removed <outbox-id>`, which settles the row and writes `account.sign_in_deleted` (`signIn: owner_step`, actor `staff`). Staging and production refuse to start when `CLOUDOPTICS_WORKOS_CLIENT_ID` is set and `CLOUDOPTICS_WORKOS_API_KEY` is not: Staging setup gives the key to both the API and the worker (`infra/digitalocean/provision.py` `RUNTIME_COMPONENTS`, tested in `test_provision.py`), so staging refuses as production does. Downgrading 0079 refuses while any row is pending.
- **Stale tokens (S2; review item 1).** The tombstone keeps `deleted_subject_hash = HMAC(K_deleted, old sign-in ID)` (§1). `app_user_sign_in` refuses a token for that subject with `401 account_deleted` and `WWW-Authenticate: Bearer error="invalid_token"`: always while the sign-in's deletion at the provider is pending (`sign_in_deleted_at` is NULL exactly while the outbox row exists: the tombstone writes both, and `account_provider_settle` removes the row and sets the time in one transaction), and after that when the token's session began before the confirmation. The session start is `auth_time` when the token has it, else `iat`; a token with neither counts as before. The first version compared `iat` with `deleted_at`, and a session the provider refreshed after the erasure got a new `iat` and recreated the account with the person's email and name (the reviewer's probe; OIDC Core 1.0 §12.2: a refreshed token's `iat` is the time it is issued, and its `auth_time` stays "the time of the original authentication"; WorkOS access tokens carry `auth_time`). The check runs in the database on every request, so a profile cached in another process cannot bring the account back.
- **Other sessions on our side.** The API keeps no sessions of its own: each request's bearer token goes through `app_user_sign_in`, so every other browser of the person gets `401 account_deleted` on its next request. The web app now signs out on that answer, the provider's session included (`apps/web/src/api/http.ts`). The WorkOS sessions themselves end when WorkOS deletes the user; its docs do not say so, so the database rule does not rely on it.
- **The hash goes too (review item 3).** The hash is a pseudonym, so personal data (UK GDPR Recital 26). The `sign_in_hashes` retention class removes it once the provider's confirmation is older than its period (§2; off and in dry run like the others). A CHECK keeps it on every tombstone until the confirmation.
- **Emails and invitations (S3; review item 4).** New audit entries record ids and counts, never email addresses (`invite.created`, `invite.revoked`, `member.joined`, connect invitations, report and budget recipients). On deletion the person's invitations go: the workspace invitations they accepted or that are addressed to their email, and the cloud-connect invitations addressed to it. The deletion's own audit entries (`member.left`, `account.deleted`) record no IP address or browser; the entries the person made earlier keep theirs for the audit period. The pages and the dialog say so, and that audit entries written by earlier versions and our record of emails sent may still hold the address until their own period ends.
- **Staff erasure.** For a person who cannot sign in, after their request is verified and they belong to no workspace: `python -m cloudoptics.identity.account_cli erase <user-id>` (docs/11g RB-14) erases the account as the Settings route does and writes `account.deleted` (`reason: staff_request`).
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

- UK GDPR Art 17 gives the right to erasure now, so account deletion is the one exception to "every new feature is off by default". The dialog makes the person type their email address before the button works, and the API checks it again. There is no fresh sign-in step: OWASP ASVS 5.0 V7.5.1 (level 2) asks for re-authentication before changing sensitive account attributes such as the email address or MFA, and no requirement names account deletion; V7.4.2 (level 1, end sessions when an account is deleted) is met by §4's refusal of the account's tokens (pending, then by session start). V7.5.3 (level 3) would ask for a recent sign-in before a highly sensitive operation; requiring an `auth_time` within 15 minutes is not done in this round: the API would need a new error and the web app a re-authentication round trip through AuthKit, which is more than the review's "cheap and clean" bar (review item 7, optional).

### 10. Decisions recorded for the founder (can be overridden)

1. Retention periods and switches live in `retention_policy`; changing them is a reviewed migration, not a setting (§2).
2. The floors and ceilings in §2's table.
3. The app keeps its own switch and dry run as a second gate (§2).
4. Deleting the sign-in at WorkOS runs from an outbox, after the erasure commits (§4).
5. An erased account's tokens are refused through a keyed hash on the tombstone: all of them while the provider's deletion is pending, then those whose session began before its confirmation; a new session after that may create a new account. The hash goes once the `sign_in_hashes` period has passed (§4).
6. Audit entries record ids, not email addresses; old entries are not rewritten (the hash chain covers them) (§4).
7. Admin routes and platform admins are exempt from the terms gate (§5).
8. Production refuses to start without `CLOUDOPTICS_RATE_LIMIT_KEY`; staging may derive from `CLOUDOPTICS_LOCAL_DATA_KEY`, with a warning (§1).
12. An owner step keeps its outbox row until an owner confirms; staging and production refuse to start with a WorkOS client and no WorkOS API key (§4).
9. Owner policies open only inside the functions, through `app.retention` (§6).
10. Account deletion is always on, with a typed confirmation and no fresh sign-in (§9).
11. What the export leaves out is sent on request within D23 days (§7).

## Consequences

- PM decisions still open: every period (R3-R12) and D23; until then nothing is deleted. With purges on, R4's 12 months contradicts docs/09 §2.4's "3 years archived": there is no archive, so a purged entry is gone except from backups.
- Owner actions: set `CLOUDOPTICS_RATE_LIMIT_KEY` (32+ random bytes) for the API and the worker before production starts (it refuses without it), and on staging while `account_provider_outbox` is empty (§1), so that the data key does not serve two purposes (NIST SP 800-57 Part 1 Rev. 5 §5.2; SP 800-108r1-upd1 §5). Run Staging setup with the `WORKOS_API_KEY` secret so that the worker has the WorkOS API key as well as the API (code does this since 22 Oct 2026; whether the live worker has it couldn't be checked from here): with this change staging refuses to start without it. Check the WorkOS maximum session length and keep the `sign_in_hashes` period at least that long.
- Switching a purge on: a migration that updates `retention_policy` (rows on, still dry run), `CLOUDOPTICS_RETENTION_PURGE_ENABLED=true`, read a day of counts, then a migration that sets `dry_run` false. The pages quote the migration (`apps/site/src/data/legal.json`), so `legal-pages.test.mjs` fails until they are rewritten in the same pull request.
- An erased person's past audit entries keep their IP address and browser, and entries written before this change may hold their email address (ADR-015: the chain is not rewritten). The deletion's own entries hold neither.
- Downgrading 0079 also drops the hashes, so tokens of accounts erased earlier are no longer refused; it refuses while a sign-in deletion is pending, and the runbook says to wait out the `sign_in_hashes` period too.
- A workspace with more than about 7 years of cost history needs more than the 10 exports an hour (`429`); none exists yet.

## Sources (read 24 Dec 2026)

- UK GDPR Art 5, 17, 25, 28, 32: https://www.legislation.gov.uk/eur/2016/679/article/5, /article/17, /article/25, /article/28, /article/32
- RFC 2104, HMAC: https://www.rfc-editor.org/rfc/rfc2104
- NIST SP 800-108r1-upd1, §4.1 KDF in counter mode: https://csrc.nist.gov/pubs/sp/800/108/r1/upd1/final
- NIST SP 800-107 Rev. 1 (being withdrawn): https://csrc.nist.gov/pubs/sp/800/107/r1/final
- NIST SP 800-57 Part 1 Rev. 5, §5.2 Key Usage: https://csrc.nist.gov/pubs/sp/800/57/pt1/r5/final
- RFC 7519 §4.1.6 (`iat`, optional): https://www.rfc-editor.org/rfc/rfc7519#section-4.1.6; RFC 6750 §3.1 (`invalid_token`): https://www.rfc-editor.org/rfc/rfc6750#section-3.1
- OpenID Connect Core 1.0, §2 (`auth_time`: "Time when the End-User authentication occurred") and §12.2 (on refresh, `iat` "MUST represent the time that the new ID Token is issued", and `auth_time` "MUST represent the time of the original authentication"): https://openid.net/specs/openid-connect-core-1_0.html
- WorkOS access token reference (claims include `iat` and `auth_time`; no descriptions): https://workos.com/docs/reference/authkit/session-tokens/access-token; WorkOS sessions ("Refreshes will succeed as long as the user's session is still active"; maximum session length and inactivity timeout are dashboard settings, no defaults given; nothing on what deleting a user does to sessions): https://workos.com/docs/user-management/sessions
- NIST SP 800-108r1-upd1 §5 Key Hierarchy ("those key-derivation keys shall not be used for any purpose other than key derivation"): https://nvlpubs.nist.gov/nistpubs/SpecialPublications/NIST.SP.800-108r1-upd1.pdf
- UK GDPR Recital 26 (pseudonymised data "should be considered to be information on an identifiable natural person"): https://www.legislation.gov.uk/eur/2016/679/introduction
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
- RFC 7519 makes `iat` optional; a token without `iat` or `auth_time` is treated as issued before the deletion.
- WorkOS lists `auth_time` in its access token without saying what it means; we read it as OIDC Core §2 defines it. WorkOS does not document whether deleting a user ends their sessions or stops refreshes (couldn't check), nor a default maximum session length: so tokens are refused while the deletion is pending whatever their times, and the `sign_in_hashes` period is the owner's to match to the dashboard setting.
- The first version of this ADR said §4's `iat` check met ASVS V7.4.2; the review showed a refreshed session got past it (fixed above).
- OWASP ASVS 5.0 has no requirement that names account deletion for re-authentication (§9).
- Using `CLOUDOPTICS_LOCAL_DATA_KEY` (an AES-GCM key) also as the KDF root departs from NIST SP 800-57 Part 1 Rev. 5 §5.2 (one key, one purpose) and SP 800-108r1-upd1 §5. The first review asked for it in staging and production when the rate-limit key is unset; the second review (item 6) took it out of production, which now requires `CLOUDOPTICS_RATE_LIMIT_KEY`. Staging still departs, with a warning, until the owner sets the key.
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

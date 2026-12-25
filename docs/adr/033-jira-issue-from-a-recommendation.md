# ADR-033: Jira issue from a recommendation: Atlassian OAuth 2.0 (3LO), tokens encrypted and rotated, one issue per recommendation through an outbox job

**Status:** Proposed 25 Dec 2026 (PRD v2 stage 4b, item 4b-3 "Jira ticket from a recommendation"; work package 4b-JIRA). Built against Atlassian's documented API in test mode and off by default (`CLOUDOPTICS_JIRA_ISSUES`). The owner registers the Atlassian app before it can be turned on (§8). The plan check waits for 4a-BILL (§7).

## Context

PRD v2 §4b asks for "Jira ticket from a recommendation": an admin connects the workspace's Jira Cloud site; a person allowed to act on recommendations creates a Jira issue that carries the recommendation's title, a plain-language summary, the monthly saving, the evidence and a link back; the recommendation then shows the issue's key and address. Asking twice must not make a second issue. PRD v2 §7 puts Jira on Growth and above.

Jira Cloud offers two ways for an outside service to act for a customer: an API token (a person's password-like secret, pasted into our app) and OAuth 2.0 authorization code grants ("3LO"). We use 3LO: the customer never hands us a long-lived personal secret, consent is shown by Atlassian, and the grant is limited to the scopes we ask for. Atlassian's 3LO docs (read 25 Dec 2026) fix the shape of the flow:

- the browser goes to `https://auth.atlassian.com/authorize` with `audience=api.atlassian.com`, `client_id`, `scope`, `redirect_uri` ("the callback URL configured in Authorization for your app"), `state`, `response_type=code` and `prompt=consent`;
- `POST https://auth.atlassian.com/oauth/token` (JSON) trades the code for an access token (1 hour) and, with `offline_access`, a refresh token;
- refresh tokens rotate: "the refresh token you used for the request is disabled", after a 10-minute reuse interval; a refresh token unused for 90 days expires; a refused renewal answers `403` with `{"error": "invalid_grant", ...}`;
- `GET https://api.atlassian.com/oauth/token/accessible-resources` lists the sites the grant reaches (`id` is the cloudid); every API call goes to `https://api.atlassian.com/ex/jira/{cloudid}/...`;
- **no PKCE parameter and no revocation endpoint are documented** for 3LO apps. The customer removes an app from their Atlassian account settings ("Connected apps").

## Decision

### 1. One package, off by default

All of it lives in `apps/api/src/cloudoptics/integrations/jira/` (client, adf, words, tokens, jobs, routes) and `apps/web/src/pages/jira/Jira.tsx` (a lazy chunk). `Settings.jira_issues` (`CLOUDOPTICS_JIRA_ISSUES`, default false) gates everything: with it off every route answers 404 (after the usual sign-in and role checks, so a support session still sees "read only"), the job returns `skipped`, the sweep finds nothing to do and no request leaves for Atlassian. The web app reads `jiraIssues` from the workspace (`GET /v1/tenants/{id}`) and shows nothing when it is false. The demo build answers every Jira call with "not part of the demo".

### 2. The sign-in (OAuth 2.0 3LO)

1. An admin clicks **Connect Jira**. `POST .../integrations/jira/oauth/start` makes a 256-bit `state` (`secrets.token_urlsafe(32)`), stores only its SHA-256 (with a label of its own) in `oauth_state` (provider `jira`, the workspace, the admin's membership, `expires_at` 10 minutes) and returns Atlassian's authorize URL. The web app keeps `{workspace, state}` in `sessionStorage` (this tab only) and sends the browser to Atlassian.
2. Atlassian sends the browser back to the web page `<app URL>/settings/jira/callback` (`jira_callback_url`; the exact string registered in the Atlassian app, RFC 9700 §2.1 / §4.1.3). The page reads `code` and `state`, removes them from the address bar (`history.replaceState`), refuses a `state` it did not start (no API call), and posts both to `POST .../oauth/callback`. The page loads no third-party content, and `index.html` sets the referrer policy `strict-origin-when-cross-origin` (a `meta` element), so no other site is sent the address with the code (RFC 9700 §4.2.4).
3. The callback **uses the state up first**, in the request's own transaction: `UPDATE oauth_state SET used_at = now() WHERE state_hash = :h AND user_id = :u AND provider = 'jira' AND used_at IS NULL AND expires_at > now()`. Row-level security hides other workspaces' rows, so a state is good once, for the admin who started it, in the workspace it was started for, for 10 minutes. Then the transaction commits (`db.release`): a failed exchange still leaves the state used, so a code cannot be replayed with it (RFC 9700 §4.7.1, OWASP OAuth 2.0 cheat sheet "state").
4. With no database connection held (ADR-029 §8), the code is traded for tokens; the granted `scope` is checked **before** the grant is used (both `read:jira-work` and `write:jira-work`, or nothing is kept: `422 jira_scope`); the sites are read (none: `422 jira_no_site`). The tokens are encrypted (§4), the connection resumes, and one row is written per workspace (`jira_connection`, `UNIQUE (tenant_id)`). A sign-in over an existing connection keeps its id, so the ciphertexts stay bound to it; a row another admin made meanwhile is not overwritten (`409 jira_changed`). The audit row (`jira.connected` / `jira.reconnected`) is written last, with the site and the number of sites, never a token.
5. The admin chooses the site (when the grant reaches several), the project and the kind of issue. Only projects the Jira user can create issues in are listed (`GET /rest/api/3/project/search?action=create`), and only that project's issue types, subtasks left out (`GET /rest/api/3/issue/createmeta/{project}/issuetypes`). `PUT .../target` checks both with Jira again before storing them (`jira.target_set`).

No PKCE: Atlassian documents no `code_challenge` for 3LO, and an authorization server that does not support it ignores or refuses unknown parameters. The client secret stays on the server (a confidential client, RFC 9700 §2.1.1 allows state as the CSRF defence for it), the state is single use, bound to the admin and the workspace, and the redirect URI is exact.

### 3. Scopes: least privilege

`read:jira-work write:jira-work offline_access` (RFC 9700 §2.3). `read:jira-work` lists projects and issue types; `write:jira-work` creates the issue; `offline_access` gives the refresh token, so an issue asked for while the admin is away can still be created. No `read:jira-user` (nothing reads people), no `manage:*`, no granular scopes needing more.

### 4. Tokens at rest, renewal, reconnection

- Each token is its own ciphertext (`access_enc`, `refresh_enc`) made by the connection-secret encryptor (`connectors/crypto.py`: AES-GCM, KMS envelope in production, the workspace id as associated data). Inside, the token is wrapped with the connection id and which token it is (`{"v": "jira-1", "c": <connection id>, "k": "access"|"refresh", "t": <token>}`), so a ciphertext copied to another row, workspace or column does not open there (`TokenSealError`).
- Tokens are never logged, returned, put in an exception or `repr`, or written to the audit log. `client.Grant`'s `repr` hides them; errors carry a kind and a short code only, never Atlassian's response body.
- An access token due within 2 minutes is renewed before use; a `401` from Jira forces one renewal and one more try. Renewal runs with no database connection held, so two renewals can race. Each row carries `token_version`; a renewal is stored only over the version it renewed (compare and set) and bumps it. The loser keeps its own new access token for the call it is making and drops its refresh token; within Atlassian's 10-minute reuse interval both renewals succeed, so neither call fails.
- A refused renewal (`403 invalid_grant`, or any other definite refusal) means the person must sign in again. In its own short transaction the row loses both tokens, becomes `reconnect` with `last_error = refresh_refused`, and the system writes `jira.reconnect_needed`. Nothing goes on with tokens Atlassian refused. If another renewal already stored newer tokens, those are used instead. Atlassian not answering a renewal (timeout, 5xx, 429) keeps the tokens: they may still be good.
- **Disconnect** (`DELETE .../integrations/jira`, admin) deletes the row and its tokens and writes `jira.disconnected`. Atlassian documents no revocation for 3LO apps, so the web app tells the admin to remove Cloudoptics under "Connected apps" in their Atlassian account. Issue links are kept (they are the workspace's history) and removed with the workspace (`privacy/deletion.py`).

Known limit: a ciphertext is re-encrypted only when it changes (sign-in, renewal). After a KMS key rotation, the old key version must stay usable for decryption until every connection has renewed once (an hour of use, or the next sign-in), as for every other connection secret.

### 5. What the issue says

- **Summary:** the recommendation's title, on one line, control characters removed, cut to 254 characters (Jira's validation answers "Summary must be less than 255 characters").
- **Description:** an Atlassian Document Format document (Jira REST v3 requires ADF for `description`): a heading and paragraph for what to change (the rule name as the web app shows it, the resource, the account in the provider's own word, the region), the monthly cost now, after and the saving with how it was worked out, whether it can be undone, the evidence as a bullet list with the web app's labels, the steps (a checklist or console steps; never CLI commands, which may need permissions the reader does not have) and a link back (`<app URL>/recommendations/{id}`). Every text node is non-empty, each part is capped (500 characters, 15 items), only `http(s)` addresses become links. `adf.problems` checks the document against Atlassian's node rules and the job refuses to send one that breaks them (`bad_description`); the tests check every document with an independent reading of those rules.
- **Words:** the rule names, evidence labels and undo sentences are copies of the web app's (`words.py`); `test_jira_words.py` fails when they drift apart, and checks that none of the banned customer words of S45 reaches Jira.
- **Money:** in the requester's display currency at today's rate (`fx.view.wording`, the one conversion the API does), with the same currency footer as the emails.

### 6. Creating the issue: an outbox, one issue per recommendation and site

- `POST .../recommendations/{id}/jira-issue` (admin or member; viewers and support sessions cannot) inserts one `jira_issue_link` row, `queued`, in the request's transaction. `UNIQUE (tenant_id, recommendation_id, cloud_id)` with `ON CONFLICT DO NOTHING` makes asking twice, or two people at once, one row: the first answer is `202`, later ones `200` with the same link. The recommendation is read through row-level security, so another workspace's id inserts nothing (404). The audit row (`jira.issue_requested`) is last.
- Only after that transaction commits is the job started (inline jobs) or queued (`integrations:jira.create_issue`, queue `notifications`, one run at a time per link and per workspace). A rolled-back request leaves nothing to send; a queue that was down leaves the row, and the sweep (`integrations:jira.sweep`, every 5 minutes) queues due rows again.
- One run claims the row (`queued` to `sending`) and reads the issue's content in one short transaction, calls Jira with no database connection held, and records the outcome in a second short transaction, the audit row last (`jira.issue_created` / `jira.issue_failed`).
- Outcomes follow what Jira's answer allows. Create issue has **no idempotency key**, so anything that may have created the issue is never sent again on its own:

| Jira's answer | Outcome |
|---|---|
| `201 {id, key, self}` | `created`; the recommendation shows the key and `<site>/browse/<key>` |
| `429` to Create issue | `failed rate_limited`; not sent again on its own (Atlassian: "Only retry if the API is idempotent and the response includes a `Retry-After` header"); asking again is refused until `Retry-After` has passed (`503` with `Retry-After`) |
| `429` or no connection before Create issue was sent (the renewal; a connection that never opened) | `queued` again, not before `Retry-After` (the minimum) or the backoff (30 s doubling to 15 min, jitter 0.7–1.3); `failed` after 5 attempts |
| `401` | one forced renewal and one more try (a 401 is a definite "not created"); a second 401 is a refusal |
| other `4xx` (`ErrorCollection`) | `failed jira_refused`; asking again tries again |
| `5xx`, a timeout after sending, a `201` we cannot read, a row left `sending` for 15 minutes | `failed unconfirmed`; asking again needs the person to say they looked in Jira and found no issue (`checkedJira: true`), else `409 jira_unconfirmed` |
| connection removed, needing a new sign-in, or moved to another site since the request | `failed not_connected` / `reconnect` / `site_changed` |

- Every outside call has explicit timeouts (`httpx.Timeout(8, connect=3)` and a 10-second deadline per call). No request holds a database connection while Atlassian answers; the tests check it with the same gate as ADR-029 §8.

### 7. Who may do what; the plan

| Action | Who |
|---|---|
| See whether Jira is connected; see a recommendation's issue | everyone in the workspace |
| Create the issue (or try again) | admins and members |
| Connect, choose the target, disconnect | admins |

Jira is on Growth and above (PRD v2 §7). Plans and their limits are not on main yet: `routes.plan_allows_jira` is a marked hook (`TODO(4a-BILL)`) that allows every workspace until 4a-BILL lands, then answers with the plan's code.

### 8. Settings and the owner's part

| Setting (env `CLOUDOPTICS_…`) | Default | Use |
|---|---|---|
| `JIRA_ISSUES` | false | turns the feature on |
| `JIRA_CLIENT_ID`, `JIRA_CLIENT_SECRET` | empty | the Atlassian app's credentials (secret: a `SecretStr`, never logged) |
| `JIRA_REDIRECT_URL` | `<APP_URL>/settings/jira/callback` | must equal the app's callback URL exactly |

The owner creates an OAuth 2.0 integration in the Atlassian developer console, adds the Jira API with the scopes `read:jira-work` and `write:jira-work`, sets its callback URL to `<app URL>/settings/jira/callback`, turns on sharing under Distribution (so customers' Atlassian sites can authorize it), puts the client ID and secret in the settings, and turns `JIRA_ISSUES` on per environment after a test on staging.

## Data

Migration 0086 widens `oauth_state.provider` to `jira` and adds `jira_connection` (one per workspace) and `jira_issue_link` (one per recommendation and site). Both have row-level security enabled and forced (`tenant_isolation`); the sweep reads due link ids across workspaces through `scheduler_read` (`app_scheduler()`), as other schedulers do. Both are deleted with the workspace (`privacy/deletion.py`); a link is also deleted when its recommendation's cloud connection is removed (scoped like `recommendation_event`). Neither keeps personal data beyond the requester's user id and the site's address.

## Threats (STRIDE)

| Threat | Where | Mitigation |
|---|---|---|
| Spoofing: an attacker's code bound to a victim's workspace (login CSRF), or a callback for another workspace | OAuth callback | state 256-bit, stored hashed, single use, 10 minutes, bound to the admin and the workspace (RLS); refused before any token request; the page refuses a state it did not start |
| Spoofing: code interception | redirect | exact registered redirect URI; confidential client (secret on the server); code and state removed from the address bar; no third-party content on the page; strict referrer policy |
| Tampering: a ciphertext moved to another row or workspace | `jira_connection` | AES-GCM with the workspace as associated data; the token wrapped with the connection id and kind |
| Tampering: a lost renewal overwriting newer tokens | renewal | compare and set on `token_version` |
| Repudiation | connect, target, disconnect, issue | audit rows for each, actor and site, no tokens |
| Information disclosure: tokens in logs, answers, errors, audit | everywhere | never stored in clear, never logged or returned; errors carry kinds and codes, not bodies; tested by searching logs, answers, audit rows and the database for every token |
| Denial of service: Jira rate limits | job | `Retry-After` honoured; Create issue not resent after a 429; capped attempts with backoff and jitter |
| Denial of service: connections held during outside calls | requests and job | `release`/`resume`; explicit timeouts; tested with the ADR-029 gate |
| Elevation of privilege: a viewer creating issues, a member connecting | routes | role dependencies (viewer / member / admin); tests for each |
| Duplicate issues | job | one row per recommendation and site; unconfirmed outcomes never resent on their own |

## Consequences

- A workspace can connect one Jira Cloud site at a time (the grant may reach several; the admin picks one). Links made on an earlier site keep their address.
- A person may wait up to `Retry-After` before asking again when Jira is rate limiting; nothing creates a second issue behind their back.
- When Atlassian documents PKCE or token revocation for 3LO apps, add them (sign-in, disconnect).

## Sources (read 25 Dec 2026)

- Atlassian, "OAuth 2.0 (3LO) apps", Jira Cloud platform: https://developer.atlassian.com/cloud/jira/platform/oauth-2-3lo-apps/
- Atlassian, "Scopes for OAuth 2.0 (3LO) and Forge apps": https://developer.atlassian.com/cloud/jira/platform/scopes-for-oauth-2-3LO-and-forge-apps/
- Atlassian, Jira Cloud REST API v3, Issues, "Create issue" (`POST /rest/api/3/issue`) and "Get create metadata issue types for a project": https://developer.atlassian.com/cloud/jira/platform/rest/v3/api-group-issues/
- Atlassian, Jira Cloud REST API v3, Projects, "Get projects paginated" (`GET /rest/api/3/project/search`): https://developer.atlassian.com/cloud/jira/platform/rest/v3/api-group-projects/
- Atlassian, Jira Cloud REST API v3 OpenAPI document (`CreatedIssue`, `ErrorCollection`, `PageBeanProject`, `PageOfCreateMetaIssueTypes`): https://developer.atlassian.com/cloud/jira/platform/swagger-v3.v3.json
- Atlassian, "Rate limiting", Jira Cloud platform (last updated 22 Dec 2026): https://developer.atlassian.com/cloud/jira/platform/rate-limiting/
- Atlassian, Atlassian Document Format, "Document structure" and the node pages (`doc`, `paragraph`, `heading`, `bulletList`, `listItem`, `text`, mark `link`): https://developer.atlassian.com/cloud/jira/platform/apis/document/structure/
- OWASP, "OAuth 2.0 Protocol Cheat Sheet": https://cheatsheetseries.owasp.org/cheatsheets/OAuth2_Cheat_Sheet.html
- IETF, RFC 9700, "Best Current Practice for OAuth 2.0 Security" (§2.1, §2.1.1, §2.2.2, §2.3, §4.2.4, §4.3.2, §4.7.1): https://www.rfc-editor.org/rfc/rfc9700

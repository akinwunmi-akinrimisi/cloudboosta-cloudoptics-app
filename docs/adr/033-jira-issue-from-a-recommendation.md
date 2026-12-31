# ADR-033: Jira issue from a recommendation: Atlassian OAuth 2.0 (3LO), tokens encrypted and rotated, one issue per recommendation through an outbox job

**Status:** Proposed 25 Dec 2026 (PRD v2 stage 4b, item 4b-3 "Jira ticket from a recommendation"; work package 4b-JIRA). Built against Atlassian's documented API in test mode and off by default (`CLOUDOPTICS_JIRA_ISSUES`). The owner registers the Atlassian app before it can be turned on (§8). The plan check waits for 4a-BILL (§7).

## Context

PRD v2 §4b asks for "Jira ticket from a recommendation": an admin connects the workspace's Jira Cloud site; a person allowed to act on recommendations creates a Jira issue that carries the recommendation's title, a plain-language summary, the monthly saving, the evidence and a link back; the recommendation then shows the issue's key and address. Asking twice must not make a second issue. PRD v2 §7 puts Jira on Growth and above.

Jira Cloud offers two ways for an outside service to act for a customer: an API token (a person's password-like secret, pasted into our app) and OAuth 2.0 authorization code grants ("3LO"). We use 3LO: the customer never hands us a long-lived personal secret, consent is shown by Atlassian, and the grant is limited to the scopes we ask for. Atlassian's 3LO docs (read 25 Dec 2026) fix the shape of the flow:

- the browser goes to `https://auth.atlassian.com/authorize` with `audience=api.atlassian.com`, `client_id`, `scope`, `redirect_uri` ("the callback URL configured in Authorization for your app"), `state`, `response_type=code` and `prompt=consent`;
- `POST https://auth.atlassian.com/oauth/token` (JSON) trades the code for an access token and, with `offline_access`, a refresh token; the access token's lifetime is the answer's `expires_in` (the page states no fixed figure);
- refresh tokens rotate: "the refresh token you used for the request is disabled", after a 10-minute reuse interval; the inactivity expiry is 90 days ("A rotating refresh token expires if the user is inactive for this period"); an invalid or expired refresh token answers `403 Forbidden` with `{"error": "invalid_grant", "error_description": "Unknown or invalid refresh token."}`;
- `GET https://api.atlassian.com/oauth/token/accessible-resources` lists the sites the grant reaches (`id` is the cloudid); every API call goes to `https://api.atlassian.com/ex/jira/{cloudid}/...`;
- **no PKCE parameter and no revocation endpoint are documented** for 3LO apps. The customer removes an app from their Atlassian account settings ("Connected apps").

## Decision

### 1. One package, off by default

All of it lives in `apps/api/src/cloudoptics/integrations/jira/` (client, adf, words, tokens, jobs, routes) and `apps/web/src/pages/jira/Jira.tsx` (a lazy chunk). `Settings.jira_issues` (`CLOUDOPTICS_JIRA_ISSUES`, default false) gates everything: with it off every route answers 404 (after the usual sign-in and role checks, so a support session still sees "read only"), the job returns `skipped`, the sweep finds nothing to do and no request leaves for Atlassian. The web app reads `jiraIssues` from the workspace (`GET /v1/tenants/{id}`) and shows nothing when it is false. The demo build answers every Jira call with "not part of the demo".

### 2. The sign-in (OAuth 2.0 3LO)

1. An admin clicks **Connect Jira**. `POST .../integrations/jira/oauth/start` makes a 256-bit `state` (`secrets.token_urlsafe(32)`), stores only its SHA-256 (with a label of its own) in `oauth_state` (provider `jira`, the workspace, the admin's membership, `expires_at` 10 minutes) and returns Atlassian's authorize URL. The web app keeps `{workspace, state}` in `sessionStorage` (this tab only) and sends the browser to Atlassian.
2. Atlassian sends the browser back to the web page `<app URL>/settings/jira/callback` (`jira_callback_url`; the exact string registered in the Atlassian app, RFC 9700 §2.1 / §4.1.3). The page reads `code` and `state`, removes them from the address bar (`history.replaceState`), refuses a `state` it did not start (no API call), and posts both to `POST .../oauth/callback`. The page loads no third-party content, and `index.html` sets the referrer policy `strict-origin-when-cross-origin` (a `meta` element), so no other site is sent the address with the code (RFC 9700 §4.2.4).
3. The callback **uses the state up first**, in the request's own transaction: `UPDATE oauth_state SET used_at = now() WHERE state_hash = :h AND user_id = :u AND provider = 'jira' AND used_at IS NULL AND expires_at > now()`. Row-level security hides other workspaces' rows, so a state is good once, for the admin who started it, in the workspace it was started for, for 10 minutes. Then the transaction commits (`db.release`): a failed exchange still leaves the state used, so a code cannot be replayed with it (RFC 9700 §4.7.1, OWASP OAuth 2.0 cheat sheet "state").
4. With no database connection held (ADR-029 §8), the code is traded for tokens; the granted `scope` is checked **before** the grant is used (both `read:jira-work` and `write:jira-work`, or nothing is kept: `422 jira_scope`); the sites are read (none: `422 jira_no_site`). The tokens are encrypted (§4) and the connection resumes. The caller's role is then read again with `SELECT ... FOR SHARE` in the transaction that stores the grant: a member change locks the workspace's memberships `FOR UPDATE` first (`identity/invites.py`), and PostgreSQL makes each wait for the other ("A shared lock blocks other transactions from performing UPDATE, DELETE, SELECT FOR UPDATE..."). So an admin removed or demoted while Atlassian was answering stores nothing (`403`, as for any non-admin), or the change waits for the save and then ends the grant it finds (below). Then one row is written per workspace (`jira_connection`, `UNIQUE (tenant_id)`). A sign-in over an existing connection keeps its id, so the ciphertexts stay bound to it; a row another admin made meanwhile is not overwritten (`409 jira_changed`). The audit row (`jira.connected` / `jira.reconnected`) is written last, with the site and the number of sites, never a token.
5. The admin chooses the site (when the grant reaches several), the project and the kind of issue. Only projects the Jira user can create issues in are listed (`GET /rest/api/3/project/search?action=create`), and only that project's issue types, subtasks left out (`GET /rest/api/3/issue/createmeta/{project}/issuetypes`). `PUT .../target` checks both with Jira again before storing them (`jira.target_set`).

No PKCE yet. Atlassian documents no `code_challenge` for 3LO. RFC 6749 §3.1 says "The authorization server MUST ignore unrecognized request parameters", so sending one to a server that does not support it would be ignored and protect nothing; we cannot tell from the docs whether Atlassian checks it. For a confidential client PKCE is optional: RFC 9700 §2.1.1 makes it "RECOMMENDED" (a MUST only for public clients), and §4.7.1 says that "If an authorization server does not support PKCE, `state` or `nonce` MUST be used for CSRF protection". The client secret stays on the server, the state is single use, bound to the admin and the workspace, and the redirect URI is exact. PKCE gets tried on staging first (a sign-in with `code_challenge`/`S256`, then a token request with a wrong `code_verifier` must be refused); only if Atlassian enforces it is it added.

### 3. Scopes: least privilege

`read:jira-work write:jira-work offline_access` (RFC 9700 §2.3). `read:jira-work` lists projects and issue types; `write:jira-work` creates the issue; `offline_access` gives the refresh token, so an issue asked for while the admin is away can still be created. No `read:jira-user` (nothing reads people), no `manage:*`, no granular scopes needing more.

### 4. Tokens at rest, renewal, reconnection

- Each token is its own ciphertext (`access_enc`, `refresh_enc`) made by the connection-secret encryptor (`connectors/crypto.py`: AES-GCM, KMS envelope in production, the workspace id as associated data). Inside, the token is wrapped with the connection id and which token it is (`{"v": "jira-1", "c": <connection id>, "k": "access"|"refresh", "t": <token>}`), so a ciphertext copied to another row, workspace or column does not open there (`TokenSealError`).
- Tokens are never logged, returned, put in an exception or `repr`, or written to the audit log. `client.Grant`'s `repr` hides them; errors carry a kind and a short code only, never Atlassian's response body.
- An access token due within 2 minutes is renewed before use; a `401` from Jira forces one renewal and one more try. Renewal runs with no database connection held, so two renewals can race. Each row carries `token_version`; a renewal is stored only over the version it renewed (compare and set) and bumps it. The loser keeps its own new access token for the call it is making and drops its refresh token; within Atlassian's 10-minute reuse interval both renewals succeed, so neither call fails.
- Only `invalid_grant` means the grant is gone. RFC 6749 §5.2 defines it as "The provided authorization grant (e.g., authorization code, resource owner credentials) or refresh token is invalid, expired, revoked, does not match the redirection URI used in the authorization request, or was issued to another client", and Atlassian answers an invalid or expired refresh token with `403 invalid_grant`. Then, in its own short transaction, the row loses both tokens, becomes `reconnect` with `last_error = refresh_refused`, and the system writes `jira.reconnect_needed`. Nothing goes on with tokens Atlassian refused. If another renewal already stored newer tokens, those are used instead.
- Every other refusal from the token endpoint is read as being about our own app, not the customer's grant: `invalid_client` (a rotated or wrong client secret), `unauthorized_client`, `invalid_request`, an answer with no code. The tokens are kept and the connection stays usable; the request answers `503 jira_unavailable` with `Retry-After: 300` and a job is queued again later. The API logs a fixed line with the place, kind and status only (never the body or a secret), and writes a platform audit row `jira.client_refused` (no workspace; seen in the staff console only), at most once every 15 minutes per place (renewal, sign-in) per process. So rotating the client secret in Atlassian's console before the deploy lands costs a few failed requests and a staff signal, not every workspace's grant. Atlassian not answering a renewal (timeout, 5xx, 429) also keeps the tokens.
- Such a refusal may still be a grant that ended: people report Atlassian answering a refresh token whose app was removed with `403 unauthorized_client` ("refresh_token is invalid"), which Atlassian's page does not describe. So a renewal refused with `403` and any code but `invalid_grant` also marks the connection `last_error = access_refused`, without touching the tokens or the status (not over a newer `token_version`). Settings shows "Jira is refusing Cloudoptics' access … Connect Jira again" (`accessRefused`) and offers **Connect Jira** while still connected: an admin signs in again over the connection without disconnecting first. A renewal or sign-in that works clears the mark. A `401` or `400` is our own client (`invalid_client`): it keeps the staff signal but asks no admin to reconnect. Storing the mark is best effort: if it fails, the answer is still `503` with `Retry-After: 300` and the staff signal. What Atlassian really answers is checked on staging before turning it on (§8).
- **The admin who connected leaves.** The grant is that person's Atlassian sign-in. When they are removed from the workspace or their role drops below admin, the same transaction as the removal or role change deletes both tokens, sets `reconnect` (`last_error = admin_removed` / `admin_demoted`) and writes `jira.reconnect_needed` (after the membership audit row: one advisory lock order). Their token is never renewed again, and no new job uses it. Another admin signs in again. The Settings page reads the Jira status again after a member is removed or their role changed, so the card does not keep showing the cached "connected".
- Known limit: a job that already read the tokens and is at Atlassian when the admin is removed may still create its one issue with the access token it holds, as that admin (at most the access token's `expires_in`). Nothing is stored back: its renewal's compare and set on `token_version` fails against the ended row.
- Settings shows who connected (`connectedBy`, a current member's name) and when the sign-in was last used (`lastUsedAt`: the sign-in or the last renewal), with Atlassian's rule that an unused grant ends after 90 days.
- **Disconnect** (`DELETE .../integrations/jira`, admin, after a confirmation step in the web app) deletes the row and its tokens (`WHERE tenant_id = :t` as well as row-level security) and writes `jira.disconnected`. Atlassian documents no revocation for 3LO apps, so the web app tells the admin to remove Cloudoptics under "Connected apps" in their Atlassian account. Issue links are kept (they are the workspace's history) and removed with the workspace (`privacy/deletion.py`).

Known limit: a ciphertext is re-encrypted only when it changes (sign-in, renewal). After a KMS key rotation, the old key version must stay usable for decryption until every connection has renewed once (its next renewal, as `expires_in` runs out, or the next sign-in), as for every other connection secret.

### 5. What the issue says

- **Summary:** the recommendation's title, on one line, control characters removed, cut to 254 characters (Jira's validation answers "Summary must be less than 255 characters").
- **Description:** an Atlassian Document Format document (Jira REST v3 requires ADF for `description`): a heading and paragraph for what to change (the rule name as the web app shows it, the resource, the account in the provider's own word, the region), the monthly cost now, after and the saving with how it was worked out, whether it can be undone, the evidence as a bullet list with the web app's labels, the steps (a checklist or console steps; never CLI commands, which may need permissions the reader does not have) and a link back (`<app URL>/recommendations/{id}`). Every text node is non-empty, each part is capped (500 characters, 15 items). The only link is the one back to the web app: `adf.web_link` accepts an address only when its scheme, host and port equal `APP_URL`'s exactly, over `https` (`http` only for `localhost`, `127.0.0.1` and `::1` in development), with no user name or password in it (OWASP SSRF Prevention Cheat Sheet: an allow-list, exact comparison, no substring or suffix matching). `javascript:`, `data:`, protocol-relative and any other host are refused. `adf.problems` checks the document against Atlassian's node rules and the job refuses to send one that breaks them (`bad_description`); the tests check every document with an independent reading of those rules.
- **Words:** the rule names, evidence labels and undo sentences are copies of the web app's (`words.py`); `test_jira_words.py` fails when they drift apart, and checks that none of the banned customer words of S45 reaches Jira.
- **Money:** in the requester's display currency at today's rate (`fx.view.wording`, the one conversion the API does), with the same currency footer as the emails.

### 6. Creating the issue: an outbox, one issue per recommendation and site

- `POST .../recommendations/{id}/jira-issue` (admin or member; viewers and support sessions cannot) inserts one `jira_issue_link` row, `queued`, in the request's transaction. `UNIQUE (tenant_id, recommendation_id, cloud_id)` with `ON CONFLICT DO NOTHING` makes asking twice, or two people at once, one row: the first answer is `202`, later ones `200` with the same link. The recommendation is read through row-level security, so another workspace's id inserts nothing (404). The audit row (`jira.issue_requested`) is last.
- Only after that transaction commits is the job started (inline jobs) or queued (`integrations:jira.create_issue`, queue `notifications`, one run at a time per link and per workspace). A rolled-back request leaves nothing to send; a queue that was down leaves the row, and the sweep (`integrations:jira.sweep`, every 5 minutes) queues due rows again.
- One run claims the row (`queued` to `sending`, `attempts + 1`) in a short transaction that commits on its own. It then reads and builds the issue's content in a second one: if that fails (the recommendation cannot be read or worded) or the document breaks Atlassian's rules, the link fails at once (`not_prepared` / `bad_description`, one `jira.issue_failed`) and the page says so. A preparation error therefore never rolls the claim back, so a row cannot stay `queued` with no attempts and be queued again by every sweep. It calls Jira with no database connection held and records the outcome in a third short transaction, the audit row last (`jira.issue_created` / `jira.issue_failed`). The sweep handles each row on its own: one row that fails is logged and the others go on.
- Outcomes follow what Jira's answer allows. Create issue has **no idempotency key**, so anything that may have created the issue is never sent again on its own:

| Jira's answer | Outcome |
|---|---|
| `201 {id, key, self}` | `created`; the recommendation shows the key and `<site>/browse/<key>` |
| `429` to Create issue | `failed rate_limited`; not sent again on its own (Atlassian: "Only retry if the API is idempotent and the response includes a `Retry-After` header"); asking again is refused until `Retry-After` has passed (`503` with `Retry-After`) |
| `429` or no connection before Create issue was sent (the renewal; a connection that never opened), or Atlassian refusing our own client during the renewal | `queued` again, not before `Retry-After` (the minimum) or the backoff (30 s doubling to 15 min, jitter 0.7–1.3); `failed` after 5 attempts |
| `401` | one forced renewal and one more try (a 401 is a definite "not created"); a second 401 is a refusal |
| other `4xx` (`ErrorCollection`) | `failed jira_refused`; asking again tries again |
| `5xx`, a timeout after sending, a `201` we cannot read, a row left `sending` for 15 minutes | `failed unconfirmed`; asking again needs the person to say they looked in Jira and found no issue (`checkedJira: true`), else `409 jira_unconfirmed` |
| connection removed, needing a new sign-in, or moved to another site since the request | `failed not_connected` / `reconnect` / `site_changed` |
| the content could not be read or built, or broke Atlassian's document rules (nothing sent) | `failed not_prepared` / `bad_description` |

- Every outside call has explicit timeouts (`httpx.Timeout(8, connect=3)` and a 10-second deadline per call). No request holds a database connection while Atlassian answers; the tests check it with the same gate as ADR-029 §8.

### 7. Who may do what; the plan

| Action | Who |
|---|---|
| See whether Jira is connected; see a recommendation's issue | everyone in the workspace |
| Create the issue (or try again) | admins and members |
| Connect, choose the target, disconnect | admins |

Jira is on Growth and above (PRD v2 §7). Plans and their limits are not on main yet: `routes.plan_allows_jira` is a marked hook (`TODO(4a-BILL)`) that allows every workspace until 4a-BILL lands, then answers with the plan's code. It is asked before anything else on **Connect Jira** (`oauth/start`) and on **Create Jira issue**; a plan without Jira gets `403 plan_required`, with no row written and no call to Atlassian (tested with the hook answering no). The flag stays off in production until 4a-BILL has landed and the privacy notice names Jira.

The routes' minimum roles are pinned in `test_route_membership.MINIMUM_ROLE`.

### 8. Settings and the owner's part

| Setting (env `CLOUDOPTICS_…`) | Default | Use |
|---|---|---|
| `JIRA_ISSUES` | false | turns the feature on |
| `JIRA_CLIENT_ID`, `JIRA_CLIENT_SECRET` | empty | the Atlassian app's credentials (secret: a `SecretStr`, never logged) |
| `JIRA_REDIRECT_URL` | `<APP_URL>/settings/jira/callback` | must equal the app's callback URL exactly |

The owner creates an OAuth 2.0 integration in the Atlassian developer console, adds the Jira API with the scopes `read:jira-work` and `write:jira-work`, sets its callback URL to `<app URL>/settings/jira/callback`, and turns on sharing under Distribution (so customers' Atlassian sites can authorize it). The client ID and secret go in GitHub, never in the DigitalOcean console (a value typed there is removed by the next setup run, SETTINGS-CARRY):

- **Staging:** in Staging setup's GitHub environment (`github-pages` by default), the secret `JIRA_CLIENT_SECRET` and `JIRA_CLIENT_ID` (a secret or a variable); then run Staging setup, which puts `CLOUDOPTICS_JIRA_CLIENT_ID` and `CLOUDOPTICS_JIRA_CLIENT_SECRET` (encrypted) on the API and the worker.
- **Production:** production's own app, in the `production` environment as `PRODUCTION_JIRA_CLIENT_SECRET` (secret) and `PRODUCTION_JIRA_CLIENT_ID` (secret or variable); then Production setup with `release: current` (RB-25).

`JIRA_ISSUES` is switched on in each environment by itself, staging first, so it is a GitHub variable, not a spec value (docs/11g RB-18, switches): the variable `JIRA_ISSUES` = `true` in Staging setup's environment, then a Staging setup run; after the test on staging, `PRODUCTION_JIRA_ISSUES` = `true` in `production`, then Production setup with `release: current`. To switch it off, set the variable to `false` and run the setup again (deleting the variable keeps the value on the app). Neither spec sets it. (A spec change would not reach staging on merge either: Deploy staging redeploys the spec already on App Platform, and a spec change arrives with the next Staging setup run.) An environment without the client ID and secret still says Jira is not set up.

- **One Atlassian app per environment, never swapped.** Staging and production each keep their own client ID and secret. A refresh token sent with another app's credentials is "issued to another client", which RFC 6749 §5.2 puts under `invalid_grant`, and `invalid_grant` ends a grant: copying production's credentials into staging, or the other way round, would end every workspace's Jira grant in that environment.
- **What a dead grant looks like.** On staging, connect a Jira Cloud test site, then (a) remove the app under Connected apps in that Atlassian account and let a renewal run, and (b) reuse a refresh token more than 10 minutes after it was rotated. Record Atlassian's exact answer to each (status, `error`, `error_description`) here. If it is `invalid_grant`, the grant ends as designed; if it is a `403` with another code, the connection stays with `access_refused` and the card asks for a new sign-in; a `401` (`invalid_client`, RFC 6749 §5.2) is our own client: staff are told and no admin is asked.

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
| Elevation of privilege: a viewer creating issues, a member connecting | routes | role dependencies (viewer / member / admin), pinned in `test_route_membership`; tests for each |
| Elevation of privilege: a removed or demoted admin's grant still creating issues | membership changes | tokens deleted and `reconnect` set in the same transaction as the removal or role change; tested for both |
| Elevation of privilege: an admin removed while their sign-in is at Atlassian storing a grant anyway | OAuth callback | role read again `FOR SHARE` in the saving transaction; member changes lock `FOR UPDATE` first; tested for removal and demotion during the token request |
| Tampering: a path in the web app's Jira call reaching another route | web `jiraCall` | the web client sends Jira calls only to the Jira routes; anything else is refused before it is sent |
| Denial of service: our own client secret rotated or wrong wiping every workspace's grant | renewal, sign-in | only `invalid_grant` ends a grant (RFC 6749 §5.2); other refusals keep the tokens and raise a staff signal |
| Denial of service: one bad row (poison) blocking the queue or polling forever | job, sweep | the claim commits before preparation; preparation errors fail the link with a reason; the sweep handles rows one by one |
| Tampering: a link in the issue to another site (phishing from inside Jira) | description | the only link allowed is `APP_URL`'s exact origin over https |
| Duplicate issues | job | one row per recommendation and site; unconfirmed outcomes never resent on their own |

## Web app (WCAG 2.2)

- After **Create Jira issue** the button disappears, so focus moves to the result line (`role="status"`, `tabIndex={-1}`): "Creating the Jira issue…" and then the key or the reason are announced without moving focus again (2.4.3 Focus Order, 4.1.3 Status Messages).
- **Disconnect Jira** asks for confirmation first (a second button, "Yes, disconnect"; Cancel puts focus back).
- The nine Jira calls live in the lazy Jira chunk (`pages/jira/api.ts`); the main bundle carries one guarded `jiraCall` that sends Jira calls only to the Jira routes and refuses anything else before it is sent.

## Consequences

- A workspace can connect one Jira Cloud site at a time (the grant may reach several; the admin picks one). Links made on an earlier site keep their address.
- A person may wait up to `Retry-After` before asking again when Jira is rate limiting; nothing creates a second issue behind their back.
- When Atlassian documents PKCE or token revocation for 3LO apps, add them (sign-in, disconnect).

## Sources (read 25 Dec 2026)

- Atlassian, "OAuth 2.0 (3LO) apps", Jira Cloud platform (last updated 22 Dec 2026; rotating refresh tokens, 90-day inactivity expiry, `403 invalid_grant`, `expires_in`): https://developer.atlassian.com/cloud/jira/platform/oauth-2-3lo-apps/
- Atlassian, "Scopes for OAuth 2.0 (3LO) and Forge apps": https://developer.atlassian.com/cloud/jira/platform/scopes-for-oauth-2-3LO-and-forge-apps/
- Atlassian, Jira Cloud REST API v3, Issues, "Create issue" (`POST /rest/api/3/issue`) and "Get create metadata issue types for a project": https://developer.atlassian.com/cloud/jira/platform/rest/v3/api-group-issues/
- Atlassian, Jira Cloud REST API v3, Projects, "Get projects paginated" (`GET /rest/api/3/project/search`): https://developer.atlassian.com/cloud/jira/platform/rest/v3/api-group-projects/
- Atlassian, Jira Cloud REST API v3 OpenAPI document (`CreatedIssue`, `ErrorCollection`, `PageBeanProject`, `PageOfCreateMetaIssueTypes`): https://developer.atlassian.com/cloud/jira/platform/swagger-v3.v3.json
- Atlassian, "Rate limiting", Jira Cloud platform (last updated 22 Dec 2026): https://developer.atlassian.com/cloud/jira/platform/rate-limiting/
- Atlassian, Atlassian Document Format, "Document structure" and the node pages (`doc`, `paragraph`, `heading`, `bulletList`, `listItem`, `text`, mark `link`): https://developer.atlassian.com/cloud/jira/platform/apis/document/structure/
- OWASP, "OAuth 2.0 Protocol Cheat Sheet": https://cheatsheetseries.owasp.org/cheatsheets/OAuth2_Cheat_Sheet.html
- OWASP, "Server-Side Request Forgery Prevention Cheat Sheet" (allow-lists, exact comparison, HTTP/HTTPS only): https://cheatsheetseries.owasp.org/cheatsheets/Server_Side_Request_Forgery_Prevention_Cheat_Sheet.html
- OWASP, Application Security Verification Standard 4.0.3 (V4 access control, V7 errors and logging, V8 data protection, V13 API): https://github.com/OWASP/ASVS/tree/v4.0.3
- IETF, RFC 6749, "The OAuth 2.0 Authorization Framework" (§3.1 "MUST ignore unrecognized request parameters"; §5.2 error codes `invalid_grant`, `invalid_client`, `unauthorized_client`): https://www.rfc-editor.org/rfc/rfc6749
- W3C, "Web Content Accessibility Guidelines (WCAG) 2.2" (2.4.3 Focus Order, 4.1.3 Status Messages): https://www.w3.org/TR/WCAG22/
- §8's owner step (SETTINGS-CARRY, read 30 Dec 2026): DigitalOcean, "How to Use Environment Variables in App Platform" (a console value is encrypted and "stored in the app spec"): https://docs.digitalocean.com/products/app-platform/how-to/use-environment-variables/; DigitalOcean API, "Update an App" ("Update an existing app by submitting a new app specification"): https://docs.digitalocean.com/reference/api/reference/apps/; GitHub, "Secrets reference" (the lowest level wins: an environment secret over a repository secret of the same name): https://docs.github.com/en/actions/reference/security/secrets
- PostgreSQL 16 documentation, "Explicit Locking", §13.3.2 Row-Level Locks (`FOR SHARE` / `FOR UPDATE` conflicts; read 25 Dec 2026): https://www.postgresql.org/docs/16/explicit-locking.html
- WHATWG, "URL Standard" (Living Standard, last updated 8 December 2026; read 25 Dec 2026): https://url.spec.whatwg.org/
- TanStack Query v5, "Query Invalidation" (stale and refetched when rendered; prefix match; read 25 Dec 2026): https://tanstack.com/query/v5/docs/framework/react/guides/query-invalidation
- IETF, RFC 9700, "Best Current Practice for OAuth 2.0 Security" (§2.1, §2.1.1 PKCE "RECOMMENDED" for confidential clients, §2.2.2, §2.3, §4.2.4, §4.3.2, §4.7.1, §4.14 refresh tokens): https://www.rfc-editor.org/rfc/rfc9700

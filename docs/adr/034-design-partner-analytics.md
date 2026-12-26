# ADR-034: Design-partner analytics and the six questions (PRD v2 stage 3c)

**Status:** Proposed 25 Dec 2026 (PRD v2 stage 3c, "Beta running"; AWS only: the other clouds join in Phase 7). Staff only, so no customer setting.

## Context

Stage 3c's exit gate: "At least 8 active partners; 60% connected within 15 minutes; answers to the six questions recorded." Its items include "Ask the six design-partner questions" and "product analytics on activation and actions". Three things were missing: a list of which workspaces are design partners, a way for staff to see each partner's activation and actions (and the gate's share) from rows the app already stores, and a place to record the six answers.

The six questions are the wording approved in the **product angles review, 15 Dec 2026, decision 4, approved by the founder 15 Dec 2026; PRD v2 change log 15 Dec** ("Six design-partner questions approved."). The review itself is private and is not linked here.

The rules this work keeps (from the stage 3c brief): no third-party tracker, no new client-side tracking and no new collection of personal data about customers (GDPR Art. 5(1)(c), Art. 25; NDPA 2023 s.24(1)(c)); every figure traceable to the rows behind it; a measure whose start or end is missing says "couldn't check", never fast, slow or zero.

## Decision

### Tables (migration 0087)

- `design_partner (tenant_id PK → tenant, added_by → app_user, added_at)`: which workspaces are in the programme.
- `design_partner_answer (tenant_id, question 1..6, answer, recorded_by → app_user, recorded_at)`, primary key `(tenant_id, question)`, foreign key to `design_partner` with `ON DELETE CASCADE`. **Answers are keyed by question number, never by wording**, so a later wording change keeps old answers attached. `answer` is 1 to 2,000 characters (`CHECK`, and the API's limit).
- Both: RLS ENABLE and FORCE; in `privacy/deletion.py` `TABLES` (deleted with the workspace, not data-versioned, so in `test_conditional.UNVERSIONED`); seeded in `test_data_deletion`; `ON DELETE CASCADE` from `tenant`.
- `design_partner`: the workspace's own scope reads its row (`tenant_isolation`, `FOR SELECT` only); one cross-workspace policy, `analytics_read` (`FOR SELECT USING (app_analytics_reader())`, listed in `test_rls_lint.CROSS_TENANT_POLICIES`), lets staff list the programme. **Adding and removing a partner need the workspace's scope and the staff analytics scope** (`staff_add` `FOR INSERT`, `staff_remove` `FOR DELETE`, both `tenant_id = app_current_tenant() AND app_analytics_reader()`; review of #226 round 2). With the workspace's scope alone a partner row could be deleted, and its `ON DELETE CASCADE` would take answers that scope cannot read. PostgreSQL's documentation says referential integrity checks always bypass row security; for the cascade itself, checked on PostgreSQL 16, 25 Dec 2026: a role that saw none of a child table's rows deleted the parent row, and the cascade removed them all. `test_cross_tenant` checks these writes with the staff scope on (`STAFF_WRITES`).
- `design_partner_answer` has one policy, `staff_notes`, **narrower than tenant isolation**: `tenant_id = app_current_tenant() AND app_analytics_reader()` for reads and writes (listed in `CROSS_TENANT_POLICIES` because it is not the plain form). The answers are read one workspace at a time, in that workspace's scope, and only with the staff analytics scope on, which only the partner routes turn on, after the platform-admin and MFA checks. A customer's own requests never turn it on, so a bug in a customer route cannot read staff's notes; there is no cross-workspace read. **The deletion job** counts every table before and after deleting a workspace, in the workspace's scope; it turns the analytics scope on for those counts only (`delete_tenant_data`), or the answers would count as 0 before and the verification would not see them. Every count is by `tenant_id`, so the wider scope adds no other workspace's rows (`test_data_deletion`'s full-deletion test checks the answer is counted). It turns the scope off again only when the counts and the delete succeeded: `set_config(..., true)` lasts only for the transaction, so a failure's rollback ends it, and running anything more on an aborted transaction would fail with "current transaction is aborted" and hide the real error (`test_a_failed_workspace_deletion_surfaces_its_own_error`).
- **Who added a partner or recorded an answer is the staff member's user id** (`added_by`, `recorded_by`, `ON DELETE SET NULL`, indexed), never a copy of the email. The email is read from `app_user` each time: in the workspace's scope, 0041's `app_user_visible` lets it read the account of anyone who wrote in its audit log, and adding a partner or recording an answer writes there. When a staff member's account is erased the row stays, `NULL`, shown as "former staff". (The first version kept an email snapshot, as `map_review.decided_by_email`; review of #226 replaced it, so erasing a staff account leaves no copy here.)

### Routes (`/v1/admin/partners`, `analytics/partners.py`)

Every route depends on `partners.STAFF_DEPENDENCY`, the shared staff check SEC-A (#232) brought in: `identity.deps.staff_member` (`staff_with_mfa` decides from the token's claims, platform-admin allowlist with an MFA session, before the request takes a database session, ADR-029 §8; then the account's row is checked again). Members and viewers get 403, staff without MFA 401 `mfa_required`. It is named in that one assignment; `test_route_membership` checks it is `staff_member` and that every partner route depends on that object, and `test_staff_mfa_before_connection` checks the order. The shared check opens no scope: the routes turn the analytics read scope on themselves (`partner_staff`), and `test_the_routes_open_the_staff_scope_themselves` puts a check that opens none in its place to prove it. Responses are `Cache-Control: no-store`. `GET /` lists every partner with activation, the 15-minute verdict, actions, answered count, totals and the gate; `POST /` adds a workspace (404 unknown, 409 already in); `GET /{workspace_id}` shows one partner with the six questions and answers; `DELETE /{workspace_id}` removes it with its answers; `PUT` and `DELETE /{workspace_id}/answers/{question}` record, edit or clear one answer (question 1 to 6, else 422).

**Audit.** As the deployment review routes: a list writes `partner.listed` in each listed workspace's chain, after every read, in workspace id order; a view and every change write the workspace's chain, then the platform's (`partner.viewed`, `partner.added`, `partner.removed` with `answersDeleted`, `partner.answer_recorded` and `partner.answer_cleared` with `question`). **An answer's text is never in an audit row or a log line:** the audit log is kept when a workspace is deleted (ADR-015), and the answers must go with it. A failed answer write logs the exception's type, the workspace id and the question number only (`test_r226_failed_save_never_logs_answer` forces a failure and checks), for two reasons:

- SQLAlchemy's exception text repeats the bound parameters, answer included, unless the engine sets `hide_parameters` (every engine has since 26 Dec 2026; the rule above does not rely on it).
- **PostgreSQL's own error for a broken `CHECK` or `NOT NULL` carries the failing row** (`DETAIL: Failing row contains (...)`), answer included, unless row-level security applies to the role writing: `ExecBuildSlotValueDescription` then leaves it out, as it does when the role cannot read the columns. Checked on PostgreSQL 16, 25 Dec 2026: the app role under FORCE RLS got no `DETAIL`; a table owner with RLS not forced got `Failing row contains (9, ...)`. The app role is under FORCE RLS here, but an owner, a maintenance session or a later policy change would get the row, so the error's text is never logged. The server log does not get the bound values: `log_parameter_max_length_on_error` is 0 by default, and the statement `log_min_error_statement` logs has placeholders.

Program-wide settings came with the security work of 26 Dec 2026: every engine sets `hide_parameters`, and one handler answers database errors with a generic 500 and logs their types only (ADR-029 §4); PostgreSQL's `log_error_verbosity` is the owner's to set (ADR-029 §10).

**Answer cleaning.** Control characters are dropped (tab and new line kept, `\r\n` becomes `\n`), then the text is trimmed; an empty result is 422 (clear it with DELETE). A lone surrogate (JSON can carry one) is refused with 422 by the string type before cleaning.

### Activation (`analytics/activation.py`)

The steps are the funnel's first-time rows (`funnel_event`, migration 0038): `workspace_created`, `connect_started`, `connected`, `first_costs`, `first_recommendation`, each shown with its row id and time.

**"Connected AWS within 15 minutes"** (exit gate). The PRD's goals table names the measure "Sign-up to first cloud connected" (target: median 15 minutes or less; 60% connect); until Phase 7 the cloud is AWS.

- **Start (decided in review of #226):** when the workspace's **first member who is not Cloudoptics staff** signed up: that person's `app_user.created_at`, the first such member by `membership.created_at`. Staff are the platform-admin list (`platform_admin_emails`, compared lower-case in SQL as a bound list). So a workspace staff make for a customer starts when the customer signs up, not when staff made it; with no such member yet it is "couldn't check". Each verdict names the member's user id. Two edges, accepted: a person who signed up long before this workspace (for another one) starts early, because the measure is a person's time from sign-up; and if the first member leaves, the next one starts it. The first version started at the `workspace_created` funnel row; that is the workspace, not the sign-up the PRD names, and staff making a workspace would start it.
- **End:** the earliest `sync_run` of job type `connection.validate` with status `succeeded` for a connection whose provider is `aws`, at its `finished_at`. AWS's `run_validation` writes this row, with `finished_at = now()`, in the same transaction as the funnel's `connected` row when the result is healthy or degraded.
- **Why not the funnel's `connected` row:** the AWS, Azure, DigitalOcean and Google Cloud validations all write it (`connectors/service.py`, `providers/azure/validate.py`, `providers/digitalocean/connect.py`, `providers/gcp/connect.py`), so it means "a cloud connected", not AWS.
- **Seconds:** `end − start`, rounded up to a whole second. **Within** when 900 or less; **later** when more.
- **Couldn't check**, never a time:
  - no member outside staff (`no_start_record`);
  - an AWS connection whose status or health is healthy or degraded, but no successful AWS validation on record (`no_connect_record`; its runs went with deleted data);
  - **a lost first connection** (`connected_earlier`): the funnel's `connected` row is earlier than every successful validation still on record, of any cloud, so the first connection's runs are gone and it may have been AWS, within the 15 minutes. A lost connection decides nothing when it cannot change the outcome: an AWS time on record that is within 15 minutes still stands (the lost one was earlier still), and a lost connection after the 15 minutes cannot make it within, so what is on record stands (later; or, with no AWS time, another cloud or not connected; review of #226 round 2). All four clouds write the funnel row and their run in the same transaction (`now()`), so the two times are equal when nothing is lost;
  - an end before the start (`end_before_start`), for example staff connected AWS before the customer signed up.
- **Connected another cloud** (`other_cloud`): no AWS connection, but another cloud connected (a successful validation on record, or a connection that is healthy or degraded). Its own status, never within, never a time. For the AWS gate it counts as **not within**, in the share and the verdict: `activation.OTHER_CLOUD_IN_SHARE = True`, one constant. **Founder's call:** set it to `False` and those partners leave the share (still counted and shown on their own).
- **Too soon:** no AWS yet, and 15 minutes have not passed since the start. Not known yet: it may still connect within them. **Not connected:** otherwise.
- **Share** = within ÷ counted, counted = within + later + not connected + another cloud; 4 decimal places, half even; `null` when nobody can be counted. Too soon and couldn't check are not in it. The median of the within and later seconds is shown too (`statistics.median` semantics, half even to a whole second).
- **Verdict, with the partners not known yet** (review of #226: 2 within and 8 couldn't check had read "100%: met"; round 2: 3 within, 2 later and 5 too soon had read "met", though they could end 3 of 10). Unknown = couldn't check + too soon; with total = counted + unknown: **met** only if within ≥ 60% of the total (true however the unknowns turn out); **not met** only if within + unknown < 60% of the total (false however they turn out); otherwise **can't tell**. Exact ratios, never the rounded share. The headline gives both counts, couldn't check and too soon, beside the share.
- **The gate's other number,** "at least 8 active partners", is shown beside it (`partnerTarget`, the programme's size against 8), never folded into the verdict. What "active" means is the founder's decision (below).

### Actions (from the audit log)

Rows the workspace's people wrote (`actor_type = 'user'`), **never a Cloudoptics staff member's account**, even when staff are members of the workspace (setting it up for a customer): a row whose actor is on the platform-admin list is left out of every count and of "last recorded action". (A staff account erased later can no longer be recognised; its old rows would then count. Rare, and accepted.) Each figure has the audit ids behind it:

| Measure | Audit rows |
|---|---|
| Recommendations acted on | `recommendation.status_changed` to `in_progress` or `done`, one per recommendation |
| Recommendations dismissed | `recommendation.status_changed` to `dismissed`, one per recommendation |
| Budgets created | `budget.created` |
| Alert settings changed | `alert_settings.updated` |
| Exports made | `export.created` |
| Reports sent | `report.sent` |

Only `after ->> 'status'` is read from a row (a dismissal's reason is free text). The newest person-made audit row is shown as "last recorded action", never as a last visit.

**"Active partners" is not measured.** The app keeps no sign-in or visit times, and adding them would be new collection of personal data. The last recorded action is shown instead; what counts as "active" for the gate is a founder decision.

### Web

A staff page, `/staff/partners` and `/staff/partners/$workspaceId`, in the lazy staff chunk; demo mode answers both routes with data shaped as the API's captures. WCAG 2.2: the "added" live region is in the page while empty (screen-reader only until it has news); the scrolling region and the table have different names; an answer shows a character count (as the API counts, code points) and is never cut off while typing, with Save off while it is too long; "Saved." comes from a `role="status"` region that is in the page, empty, from the start. Clear and Remove ask first, in a group named by the question; focus moves to its Cancel (the least destructive answer, as the ARIA Authoring Practices advise for steps that are hard to undo), back to the button on Cancel, and to the answer's box once it is cleared, when the Clear button is gone (WCAG 2.4.3). **One audit row per opening:** every read writes audit rows (`partner.viewed`, or `partner.listed` for each partner), so both pages read once per opening and never again on window focus or reconnect (`refetchOnWindowFocus` and `refetchOnReconnect` off). Neither page keeps anything once it closes (`gcTime: 0`), so **every opening reads again**, whatever the app's `staleTime` (30 seconds): a partner's page writes its `partner.viewed` row and shows another staff member's edits; a cached copy would have shown an old answer that a save could then silently overwrite (review of #226 round 2). The tests for this run with the app's `staleTime`, as a test client with none would refetch on mount and hide a kept copy. Saving or clearing an answer updates the page from the reply instead of reading the partner again, so it writes no extra `partner.viewed` row. The textbox follows the stored answer whenever the page's copy changes, unless there is unsaved writing in it.

### The partner kit

`docs/design-partner-kit.md`, marked for founder review before use. It holds the six questions word for word; `test_partner_measures.py` pins them to `partner_questions.QUESTIONS`.

## What the privacy work (PR #200, ADR-027) needs to cover for these tables

1. A retention period for answers (today: until the partner is removed or the workspace deleted, then until the backups expire, 7 days).
2. Account erasure of a staff member: `added_by` and `recorded_by` are user ids that become `NULL` (`ON DELETE SET NULL`); no email is kept here.
3. Whether the "return before deletion" export includes the answers (they are about the customer's business, written by staff).
4. The two tables in its retention and erasure lists.
5. A privacy-notice row: design-partner answers (controller data; legitimate interests, product research; how long kept).
6. **A new purpose for existing records (founder action):** the privacy notice must name product analytics on the beta as a purpose of the audit log, the sign-up time and the connection records (GDPR Art. 5(1)(b), 13(1)(c); NDPA s.24(1)(b), s.27). Nothing new is collected, but the audit log was kept for accountability; using it to measure activation is a further purpose the notice has to say.

## Consequences

- Staff can show the exit gate's 15-minute share and the actions behind it from existing rows, with every figure traceable to row ids.
- Partners' answers are deleted with the workspace and when a partner leaves the programme; the audit log keeps only that an answer was recorded, by whom, when and for which question.
- The customer's audit page shows the new staff actions by their raw names (as for `costmap.review_viewed`) until labels are added.

## Alternatives

- **A product-analytics tool (PostHog, ADR-009) or new client-side events.** Rejected: new collection and a third party, which stage 3c rules out.
- **End at the funnel's `connected` row.** Rejected: written by four clouds.
- **A staff read policy on answers.** Rejected: per-workspace reads are enough and keep answers out of any cross-workspace query.
- **Plain tenant isolation on answers.** Replaced in review of #226 by `staff_notes` (tenant scope and the staff analytics scope): defence in depth, so the workspace's own scope cannot read staff's notes.
- **Start at the `workspace_created` funnel row.** Replaced in review of #226: the PRD measures from sign-up, and a workspace staff make would start it.
- **Keying answers by wording.** Rejected by the coordinator: a wording change would orphan answers.

## Sources

All read on 25 December 2026.

- GDPR, Regulation (EU) 2016/679, Art. 4(1), 5(1)(b), 5(1)(c), 5(1)(e), 13(1)(c), 25(1) and (2), 30(1), 32(1)(b): https://eur-lex.europa.eu/eli/reg/2016/679/oj/eng
- Nigeria Data Protection Act 2023, s.24(1)(a) to (f), 24(2), s.27, s.39(1) and (2): https://ndpc.gov.ng/wp-content/uploads/2024/03/Nigeria_Data_Protection_Act_2023.pdf
- OWASP ASVS 4.0.3, V8 Data Protection (8.1.1, 8.2.1, 8.2.2, 8.3.1, 8.3.2, 8.3.4, 8.3.5, 8.3.8): https://raw.githubusercontent.com/OWASP/ASVS/v4.0.3/4.0/en/0x16-V8-Data-Protection.md ; V4 Access Control (4.1.1, 4.1.2, 4.1.3, 4.1.5, 4.2.1, 4.2.2, 4.3.1): https://raw.githubusercontent.com/OWASP/ASVS/v4.0.3/4.0/en/0x12-V4-Access-Control.md ; V7 Error Handling and Logging (7.1.1, 7.1.2, 7.1.3, 7.2.2): https://raw.githubusercontent.com/OWASP/ASVS/v4.0.3/4.0/en/0x15-V7-Error-Logging.md
- PostgreSQL 16, error reporting settings (`log_parameter_max_length_on_error`, `log_min_error_statement`): https://www.postgresql.org/docs/16/runtime-config-logging.html ; `ExecBuildSlotValueDescription` and "Failing row contains" (REL_16_STABLE source): https://github.com/postgres/postgres/blob/REL_16_STABLE/src/backend/executor/execMain.c
- PostgreSQL 16, Row Security Policies (referential integrity checks and actions bypass row security): https://www.postgresql.org/docs/16/ddl-rowsecurity.html ; `set_config(..., is_local)` (true: the current transaction only): https://www.postgresql.org/docs/16/functions-admin.html ; CREATE POLICY (policies applied to `INSERT ... ON CONFLICT DO UPDATE`): https://www.postgresql.org/docs/16/sql-createpolicy.html ; string functions (`char_length`): https://www.postgresql.org/docs/16/functions-string.html ; aggregate functions: https://www.postgresql.org/docs/16/functions-aggregate.html
- SQLAlchemy 2.0, `text()` and bound parameters: https://docs.sqlalchemy.org/en/20/core/sqlelement.html ; `create_engine(hide_parameters=...)`: https://docs.sqlalchemy.org/en/20/core/engines.html
- FastAPI, Dependencies: https://fastapi.tiangolo.com/tutorial/dependencies/ ; Response headers: https://fastapi.tiangolo.com/advanced/response-headers/
- TanStack Query v5, invalidations from mutations: https://tanstack.com/query/v5/docs/framework/react/guides/invalidations-from-mutations ; updates from mutation responses: https://tanstack.com/query/v5/docs/framework/react/guides/updates-from-mutation-responses ; window focus refetching: https://tanstack.com/query/v5/docs/framework/react/guides/window-focus-refetching ; important defaults (stale queries refetch when an instance mounts, the window is refocused or the network reconnects; inactive queries kept 5 minutes): https://tanstack.com/query/v5/docs/framework/react/guides/important-defaults ; `useQuery` options (`gcTime`, `refetchOnMount`, `refetchOnWindowFocus`, `refetchOnReconnect`): https://tanstack.com/query/v5/docs/framework/react/reference/useQuery ; TanStack Router, `lazyRouteComponent`: https://tanstack.com/router/latest/docs/framework/react/api/router/lazyRouteComponentFunction
- Python 3.12, `statistics.median`: https://docs.python.org/3.12/library/statistics.html#statistics.median
- WCAG 2.2, 4.1.3 Status Messages, 3.3.1 Error Identification, 3.3.4 Error Prevention, 2.1.1 Keyboard, 2.4.3 Focus Order: https://www.w3.org/TR/WCAG22/ ; Understanding 2.4.3 (focus into revealed content, back to its trigger when it closes): https://www.w3.org/WAI/WCAG22/Understanding/focus-order.html ; WAI-ARIA Authoring Practices, modal dialog pattern (focus on the least destructive action for a step that is hard to undo; return focus to the invoking element, or to the next logical place when it is gone): https://www.w3.org/WAI/ARIA/apg/patterns/dialog-modal/ ; technique ARIA22, Using role=status (the container "destined to hold the status message" has the role): https://www.w3.org/WAI/WCAG22/Techniques/aria/ARIA22
- MDN, `Intl.NumberFormat` (`style: 'percent'`): https://developer.mozilla.org/en-US/docs/Web/JavaScript/Reference/Global_Objects/Intl/NumberFormat/NumberFormat

# ADR-034: Design-partner analytics and the six questions (PRD v2 stage 3c)

**Status:** Proposed 25 Dec 2026 (PRD v2 stage 3c, "Beta running"; AWS only: the other clouds join in Phase 7). Staff only, so no customer setting.

## Context

Stage 3c's exit gate: "At least 8 active partners; 60% connected within 15 minutes; answers to the six questions recorded." Its items include "Ask the six design-partner questions" and "product analytics on activation and actions". Three things were missing: a list of which workspaces are design partners, a way for staff to see each partner's activation and actions (and the gate's share) from rows the app already stores, and a place to record the six answers.

The six questions are the wording approved in the **product angles review, 15 Dec 2026, decision 4, approved by the founder 15 Dec 2026; PRD v2 change log 15 Dec** ("Six design-partner questions approved."). The review itself is private and is not linked here.

The rules this work keeps (from the stage 3c brief): no third-party tracker, no new client-side tracking and no new collection of personal data about customers (GDPR Art. 5(1)(c), Art. 25; NDPA 2023 s.24(1)(c)); every figure traceable to the rows behind it; a measure whose start or end is missing says "couldn't check", never fast, slow or zero.

## Decision

### Tables (migration 0087)

- `design_partner (tenant_id PK → tenant, added_by_email, added_at)`: which workspaces are in the programme.
- `design_partner_answer (tenant_id, question 1..6, answer, recorded_by_email, recorded_at)`, primary key `(tenant_id, question)`, foreign key to `design_partner` with `ON DELETE CASCADE`. **Answers are keyed by question number, never by wording**, so a later wording change keeps old answers attached. `answer` is 1 to 2,000 characters (`CHECK`, and the API's limit).
- Both: RLS ENABLE and FORCE with the tenant policy; in `privacy/deletion.py` `TABLES` (deleted with the workspace, not data-versioned, so in `test_conditional.UNVERSIONED`); seeded in `test_data_deletion`; `ON DELETE CASCADE` from `tenant`. Only `design_partner` has a cross-workspace policy, `analytics_read` (`FOR SELECT USING (app_analytics_reader())`, listed in `test_rls_lint.CROSS_TENANT_POLICIES`), so staff can list the programme. **Answers have no cross-workspace policy:** they are read one workspace at a time, in that workspace's scope, as the deployment review routes read names (ADR-024).
- Who recorded an answer is a snapshot of the staff member's email (`recorded_by_email`, `added_by_email`), as `map_review.decided_by_email` is: staff are not workspace members, so their `app_user` rows are not readable in the workspace's scope, and a snapshot avoids opening the support-console scope (least privilege).

### Routes (`/v1/admin/partners`, `analytics/partners.py`)

Every route depends on `analytics_staff` (platform-admin allowlist, verified email, MFA session; members get 403, staff without MFA 401 `mfa_required`). Responses are `Cache-Control: no-store`. `GET /` lists every partner with activation, the 15-minute verdict, actions, answered count, totals and the gate; `POST /` adds a workspace (404 unknown, 409 already in); `GET /{workspace_id}` shows one partner with the six questions and answers; `DELETE /{workspace_id}` removes it with its answers; `PUT` and `DELETE /{workspace_id}/answers/{question}` record, edit or clear one answer (question 1 to 6, else 422).

**Audit.** As the deployment review routes: a list writes `partner.listed` in each listed workspace's chain, after every read, in workspace id order; a view and every change write the workspace's chain, then the platform's (`partner.viewed`, `partner.added`, `partner.removed` with `answersDeleted`, `partner.answer_recorded` and `partner.answer_cleared` with `question`). **An answer's text is never in an audit row or a log line:** the audit log is kept when a workspace is deleted (ADR-015), and the answers must go with it. A failed answer write logs the exception's type, the workspace id and the question number only (the engine does not set `hide_parameters`, so the exception's text would carry the bound answer).

**Answer cleaning.** Control characters are dropped (tab and new line kept, `\r\n` becomes `\n`), then the text is trimmed; an empty result is 422 (clear it with DELETE).

### Activation (`analytics/activation.py`)

The steps are the funnel's first-time rows (`funnel_event`, migration 0038): `workspace_created`, `connect_started`, `connected`, `first_costs`, `first_recommendation`, each shown with its row id and time.

**"Connected AWS within 15 minutes"** (exit gate):

- **Start:** the workspace's `workspace_created` funnel row (written in the same transaction as the workspace).
- **End:** the earliest `sync_run` of job type `connection.validate` with status `succeeded` for a connection whose provider is `aws`, at its `finished_at`. AWS's `run_validation` writes this row, with `finished_at = now()`, in the same transaction as the funnel's `connected` row when the result is healthy or degraded.
- **Why not the funnel's `connected` row:** the AWS, Azure, DigitalOcean and Google Cloud validations all write it (`connectors/service.py`, `providers/azure/validate.py`, `providers/digitalocean/connect.py`, `providers/gcp/connect.py`), so it means "a cloud connected", not AWS.
- **Seconds:** `end − start`, rounded up to a whole second. **Within** when 900 or less; **later** when more.
- **Couldn't check:** no start row (`no_start_record`); no successful AWS validation run but evidence that a cloud connected (a funnel `connected` row, or an AWS connection whose status or health is healthy or degraded; `no_connect_record`); an end before the start (`end_before_start`).
- **Too soon:** not connected, and 15 minutes have not passed since the start. **Not connected:** otherwise.
- **Share** = within ÷ (within + later + not connected), 4 decimal places, half even; `null` when nobody can be counted. Too soon and couldn't check are left out and shown. **Met** compares the exact ratio with 60% (`within ≥ 0.60 × counted`), never the rounded share. The median of the within and later seconds is shown too (`statistics.median` semantics, half even to a whole second).

### Actions (from the audit log)

Person-made rows only (`actor_type = 'user'`), each figure with the audit ids behind it:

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

A staff page, `/staff/partners` and `/staff/partners/$workspaceId`, in the lazy staff chunk; demo mode answers both routes with data shaped as the API's captures.

### The partner kit

`docs/design-partner-kit.md`, marked for founder review before use. It holds the six questions word for word; `test_partner_measures.py` pins them to `partner_questions.QUESTIONS`.

## What the privacy work (PR #200, ADR-027) needs to cover for these tables

1. A retention period for answers and for the staff email snapshots kept with them (today: until the partner is removed or the workspace deleted).
2. Account erasure of a staff member: their email in `design_partner.added_by_email` and `design_partner_answer.recorded_by_email`.
3. Whether the "return before deletion" export includes the answers (they are about the customer's business, written by staff).
4. The two tables in its retention and erasure lists.
5. A privacy-notice row: design-partner answers (controller data; legitimate interests, product research; how long kept).

## Consequences

- Staff can show the exit gate's 15-minute share and the actions behind it from existing rows, with every figure traceable to row ids.
- Partners' answers are deleted with the workspace and when a partner leaves the programme; the audit log keeps only that an answer was recorded, by whom, when and for which question.
- The customer's audit page shows the new staff actions by their raw names (as for `costmap.review_viewed`) until labels are added.

## Alternatives

- **A product-analytics tool (PostHog, ADR-009) or new client-side events.** Rejected: new collection and a third party, which stage 3c rules out.
- **End at the funnel's `connected` row.** Rejected: written by four clouds.
- **A staff read policy on answers.** Rejected: per-workspace reads are enough and keep answers out of any cross-workspace query.
- **Keying answers by wording.** Rejected by the coordinator: a wording change would orphan answers.

## Sources

All read on 25 December 2026.

- GDPR, Regulation (EU) 2016/679, Art. 4(1), 5(1)(c), 5(1)(e), 25(1) and (2), 30(1), 32(1)(b): https://eur-lex.europa.eu/eli/reg/2016/679/oj/eng
- Nigeria Data Protection Act 2023, s.24(1)(a) to (f), 24(2), s.39(1) and (2): https://ndpc.gov.ng/wp-content/uploads/2024/03/Nigeria_Data_Protection_Act_2023.pdf
- OWASP ASVS 4.0.3, V8 Data Protection (8.1.1, 8.2.1, 8.2.2, 8.3.1, 8.3.2, 8.3.4, 8.3.5, 8.3.8): https://raw.githubusercontent.com/OWASP/ASVS/v4.0.3/4.0/en/0x16-V8-Data-Protection.md ; V4 Access Control (4.1.1, 4.1.2, 4.1.3, 4.1.5, 4.2.1, 4.2.2, 4.3.1): https://raw.githubusercontent.com/OWASP/ASVS/v4.0.3/4.0/en/0x12-V4-Access-Control.md ; V7 Error Handling and Logging (7.1.1, 7.1.2, 7.1.3, 7.2.2): https://raw.githubusercontent.com/OWASP/ASVS/v4.0.3/4.0/en/0x15-V7-Error-Logging.md
- PostgreSQL 16, Row Security Policies: https://www.postgresql.org/docs/16/ddl-rowsecurity.html ; CREATE POLICY (policies applied to `INSERT ... ON CONFLICT DO UPDATE`): https://www.postgresql.org/docs/16/sql-createpolicy.html ; string functions (`char_length`): https://www.postgresql.org/docs/16/functions-string.html ; aggregate functions: https://www.postgresql.org/docs/16/functions-aggregate.html
- SQLAlchemy 2.0, `text()` and bound parameters: https://docs.sqlalchemy.org/en/20/core/sqlelement.html ; `create_engine(hide_parameters=...)`: https://docs.sqlalchemy.org/en/20/core/engines.html
- FastAPI, Dependencies: https://fastapi.tiangolo.com/tutorial/dependencies/ ; Response headers: https://fastapi.tiangolo.com/advanced/response-headers/
- TanStack Query v5, invalidations from mutations: https://tanstack.com/query/v5/docs/framework/react/guides/invalidations-from-mutations ; TanStack Router, `lazyRouteComponent`: https://tanstack.com/router/latest/docs/framework/react/api/router/lazyRouteComponentFunction
- Python 3.12, `statistics.median`: https://docs.python.org/3.12/library/statistics.html#statistics.median

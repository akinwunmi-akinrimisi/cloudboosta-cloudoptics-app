"""PRD v2 REV (ADR-038): the founder weekly review.

- ``notification.status`` also allows ``sending``: the review claims each recipient's line in
  the email log (the weekly digest's key, ``digest:<week>:<email>``), one person at a time, and
  commits before it calls Postmark, then writes ``sent`` or ``failed``. A line left at
  ``sending`` (the worker stopped between the two, or Postmark's answer was unclear) counts as
  done, so nobody gets the week's email twice. Expand only: earlier releases never write it,
  and their "done" test (``status <> 'failed'``) already counts it.
- ``weekly_review``: the week's actions, at most five recommendation ids in order, written by
  the first send of the week. The app shows the same five as the email.
- ``review_link``: one row per "Mark as done" or "Not relevant" link in a review email, for one
  recipient and one recommendation. Only a SHA-256 of the link's 32 random bytes is kept. A link
  works once (``used_at``) and until ``expires_at``. It goes with its recommendation and its
  user (ON DELETE CASCADE). ``scheduler_expire_*``: the daily clean-up (``review_link.expire``)
  runs without a workspace (``app_scheduler()``, 0003) and can see and delete expired links
  only, as for exports (0033).

Both tables: RLS ENABLE + FORCE with the tenant policy, like every tenant table. The downgrade
marks lines still at ``sending`` as ``skipped`` (never sent again) with FORCE lifted for the
owner inside its transaction (0075), then restores the old check.

Revision ID: 0094
Revises: 0093
"""

from cloudoptics.platform.migration_sql import run_sql

revision = "0094"
down_revision = "0093"
branch_labels = None
depends_on = None

APP_ROLE = "cloudoptics_app"

UPGRADE = f"""
ALTER TABLE notification DROP CONSTRAINT IF EXISTS notification_status_check;
ALTER TABLE notification ADD CONSTRAINT notification_status_check
  CHECK (status IN ('sent', 'failed', 'skipped', 'sending'));

CREATE TABLE weekly_review (
  tenant_id          uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  week_start         date NOT NULL CHECK (extract(isodow FROM week_start) = 1),
  recommendation_ids uuid[] NOT NULL CHECK (cardinality(recommendation_ids) <= 5),
  created_at         timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, week_start)
);

CREATE TABLE review_link (
  id                 uuid PRIMARY KEY,
  tenant_id          uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  user_id            uuid NOT NULL REFERENCES app_user(id) ON DELETE CASCADE,
  recommendation_id  uuid NOT NULL REFERENCES recommendation(id) ON DELETE CASCADE,
  action             text NOT NULL CHECK (action IN ('done', 'not_relevant')),
  week_start         date NOT NULL,
  secret_hash        bytea NOT NULL CHECK (length(secret_hash) = 32),
  created_at         timestamptz NOT NULL DEFAULT now(),
  expires_at         timestamptz NOT NULL,
  used_at            timestamptz,
  CONSTRAINT review_link_expiry CHECK (expires_at > created_at)
);
CREATE INDEX ON review_link (recommendation_id);
CREATE INDEX ON review_link (expires_at);

ALTER TABLE weekly_review ENABLE ROW LEVEL SECURITY;
ALTER TABLE weekly_review FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON weekly_review
  USING (tenant_id = app_current_tenant())
  WITH CHECK (tenant_id = app_current_tenant());
GRANT SELECT, INSERT, DELETE ON weekly_review TO {APP_ROLE};

ALTER TABLE review_link ENABLE ROW LEVEL SECURITY;
ALTER TABLE review_link FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON review_link
  USING (tenant_id = app_current_tenant())
  WITH CHECK (tenant_id = app_current_tenant());
CREATE POLICY scheduler_expire_read ON review_link FOR SELECT
  USING (app_scheduler() AND expires_at < now());
CREATE POLICY scheduler_expire_delete ON review_link FOR DELETE
  USING (app_scheduler() AND expires_at < now());
GRANT SELECT, INSERT, UPDATE, DELETE ON review_link TO {APP_ROLE};
"""

DOWNGRADE = """
DROP TABLE IF EXISTS review_link CASCADE;
DROP TABLE IF EXISTS weekly_review CASCADE;
-- FORCE RLS hides every row from a schema owner without BYPASSRLS (the managed cluster's), so
-- the lines still being sent are marked with FORCE lifted inside this transaction (0075).
ALTER TABLE notification NO FORCE ROW LEVEL SECURITY;
UPDATE notification SET status = 'skipped' WHERE status = 'sending';
ALTER TABLE notification FORCE ROW LEVEL SECURITY;
ALTER TABLE notification DROP CONSTRAINT IF EXISTS notification_status_check;
ALTER TABLE notification ADD CONSTRAINT notification_status_check
  CHECK (status IN ('sent', 'failed', 'skipped'));
"""


def upgrade() -> None:
    run_sql(UPGRADE)


def downgrade() -> None:
    run_sql(DOWNGRADE)

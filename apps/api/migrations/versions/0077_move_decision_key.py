"""Cost map S5b PR 9 (plan Task 28): each tune move row's decision key, one open build request
per item.

- ``map_move_eval.decision_key``: the move's ``decision_key`` (``deploy.plan.decision_key``) as the
  report job worked it out, written with the report (``deploy_reviews`` step 4), as 0074 does
  for each option row. A build request for a move (``Ask Cloudboosta to build this``) keeps it,
  so the report job can tell when the advice it asked about moved (``deploy_reviews`` step 2).
  NULL without the application's answers, and on rows written before this migration.

- ``map_build_request_one_open``: at most one request per item (tenant, application, workload,
  item) that isn't closed, the route's dedupe rule exactly (``open`` and ``contacted`` both
  count; a closed request doesn't, so the team may ask again). The group lock already serialises
  two requests; the index holds without it, and the route answers a lost race like a repeat.
  Nothing wrote the table before plan Task 28, so no duplicate can exist.

The app role may update that column only. No backfill: a report made before this has no key,
and a request on it records none (the item's presence and status still mark it).

Revision ID: 0077
Revises: 0073 (#193, plan Task 37, merged first; 0075 and 0076 are the other session's)
"""

from cloudoptics.platform.migration_sql import run_sql

revision = "0077"
down_revision = "0073"
branch_labels = None
depends_on = None

APP_ROLE = "cloudoptics_app"

UPGRADE = f"""
ALTER TABLE map_move_eval
  ADD COLUMN decision_key bytea CHECK (decision_key IS NULL OR octet_length(decision_key) = 32);
GRANT UPDATE (decision_key) ON map_move_eval TO {APP_ROLE};
CREATE UNIQUE INDEX map_build_request_one_open
  ON map_build_request (tenant_id, group_id, workload_id, item_id) WHERE status <> 'closed';
"""

DOWNGRADE = f"""
DROP INDEX IF EXISTS map_build_request_one_open;
REVOKE UPDATE (decision_key) ON map_move_eval FROM {APP_ROLE};
ALTER TABLE map_move_eval DROP COLUMN IF EXISTS decision_key;
"""


def upgrade() -> None:
    run_sql(UPGRADE)


def downgrade() -> None:
    run_sql(DOWNGRADE)

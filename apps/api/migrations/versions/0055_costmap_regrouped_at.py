"""Application cost map, stage 2: a lost settings regroup is found by the hourly sweep.

- ``map_snapshot.regrouped_at``: when the snapshot's memberships were last computed
  (``build.regroup``), with the settings of that transaction. NULL for a snapshot not
  regrouped since this column was added; the sweep then reads ``built_at``.
- ``map_setting`` gets ``scheduler_read``: the hourly ``costmap.build_sweep`` compares each
  workspace's ``updated_at`` with its connections' visible snapshot, across workspaces,
  read-only, and queues a regroup when the settings are newer (the request's own after-commit
  job is the fast path; a crash between the commit and that enqueue would otherwise lose it).

Revision ID: 0055
Revises: 0054
"""

from cloudoptics.platform.migration_sql import run_sql

revision = "0055"
down_revision = "0054"
branch_labels = None
depends_on = None

UPGRADE = """
ALTER TABLE map_snapshot ADD COLUMN regrouped_at timestamptz;
CREATE POLICY scheduler_read ON map_setting FOR SELECT USING (app_scheduler());
"""

DOWNGRADE = """
DROP POLICY IF EXISTS scheduler_read ON map_setting;
ALTER TABLE map_snapshot DROP COLUMN IF EXISTS regrouped_at;
"""


def upgrade() -> None:
    run_sql(UPGRADE)


def downgrade() -> None:
    run_sql(DOWNGRADE)

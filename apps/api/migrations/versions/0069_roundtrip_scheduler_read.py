"""Judge (a2)'s round-trip verdicts reach every workspace's report (#177 review I1).

PR 12b-2 writes one ``map_judge_run`` row per judged translation under the workspace that owns
the staging connection. Every workspace's report caps its translations' confidence by those
verdicts, so the report reads them across workspaces: ``scheduler_roundtrip_read`` lets a
session that set ``app.scheduler`` (``scheduler_scope``) SELECT ``roundtrip`` rows only, the
same pattern as the other ``scheduler_read`` policies. A request session never sets that flag,
so it still sees its own workspace's rows only. The reader also names the platform workspace
(``Settings.roundtrip_workspace``), so no other workspace's run can cap anyone.

Revision ID: 0069
Revises: 0068
"""

from cloudoptics.platform.migration_sql import run_sql

revision = "0069"
down_revision = "0068"
branch_labels = None
depends_on = None

UPGRADE = """
CREATE POLICY scheduler_roundtrip_read ON map_judge_run FOR SELECT
  USING (app_scheduler() AND kind = 'roundtrip');
"""

DOWNGRADE = """
DROP POLICY IF EXISTS scheduler_roundtrip_read ON map_judge_run;
"""


def upgrade() -> None:
    run_sql(UPGRADE)


def downgrade() -> None:
    run_sql(DOWNGRADE)

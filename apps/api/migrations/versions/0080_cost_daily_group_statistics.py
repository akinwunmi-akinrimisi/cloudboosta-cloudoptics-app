"""PRD v2 stage 3a (ADR-028): how many service, region and usage-type groups cost_daily has.

The planner estimates the groups of ``GROUP BY service_code, region_id, usage_type`` by
multiplying each column's distinct values: about 31,000 for one month of the largest workspace
at 3x volume, where there are 292. With that many it sorts the month's 115,000 rows instead of
hashing them, and the sort outgrows work_mem (4 MB) and goes to disk: seconds for "what
changed" on the Overview. An ``ndistinct`` statistics object counts the combinations together
(PostgreSQL 16 docs, 14.2.2.2); ANALYZE builds it, so the migration runs one.

A statistics object is a catalog entry plus what ANALYZE stores: no index, nothing to maintain
on writes. ANALYZE reads a random sample of a large table and "requires only a read lock on
the target table, so it can run in parallel with other activity on the table" (PostgreSQL docs,
ANALYZE). The table's owner may run it, and row-level security does not apply to it, so it
runs the same as the database owner (doadmin) on the managed cluster.

Revision ID: 0080
Revises: 0077
"""

from cloudoptics.platform.migration_sql import run_sql

revision = "0080"
# main's head at the last rebase (0077, #199); re-pointed to the last stage 3a migration at
# merge.
down_revision = "0077"
branch_labels = None
depends_on = None

UPGRADE = """
CREATE STATISTICS IF NOT EXISTS cost_daily_group_ndistinct (ndistinct)
    ON service_code, region_id, usage_type FROM cost_daily;
ANALYZE cost_daily;
"""

DOWNGRADE = """
DROP STATISTICS IF EXISTS cost_daily_group_ndistinct;
"""


def upgrade() -> None:
    run_sql(UPGRADE)


def downgrade() -> None:
    run_sql(DOWNGRADE)

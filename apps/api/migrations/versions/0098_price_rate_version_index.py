"""PRICES-2 (#239 follow-ups n1 and n2): the current Price List version of each (service,
Region) is read from an index, and each listed ref remembers when a caller last asked for it.

**n1.** ``price_source.CURRENT_SKUS`` and ``CURRENT_RATES`` pick each group's newest version by
``publication_date DESC, version DESC, fetched_at DESC`` (review #239 S1). 0064's index
(region, service, fetched_at DESC) cannot give that order, so both read every row of every
version. Measured on 31 Dec 2026 with ``EXPLAIN (ANALYZE, BUFFERS)``, warm, on 410,400 rows
(four Regions, 30 services, 12 versions each, 334 MB): ``CURRENT_SKUS`` 85 ms, and
``CURRENT_RATES`` 4,179 ms for four Regions (149,000 buffers and a sort spilled to disk). On
``aws_price_rate_version_idx`` (region, service, publication_date DESC, version DESC,
fetched_at DESC), with ``CURRENT_RATES`` walking each Region's services on it: 19 ms and
283 ms (8,844 buffers). Pruning old versions instead (one kept besides the current one, 68,400
rows) gave 19 ms and 713 ms, and needs a DELETE grant the app role has never had (0064) and a
job to run it; so the index, and old versions stay. The new index leads with the old one's
columns (region, service), so ``PRICED_REGIONS`` reads it as it read the old one, and the old
index is dropped.

Built ``CONCURRENTLY`` outside the migration's transaction (``ensure_valid_index``, as 0070 and
0093): the price writers keep writing while it builds. PostgreSQL 16, "CREATE INDEX"
(https://www.postgresql.org/docs/16/sql-createindex.html, read 31 Dec 2026): "PostgreSQL
supports building indexes without locking out writes." A build that fails (a statement
timeout behind a long transaction, a cancel) leaves its INVALID index ("the CREATE INDEX
command will fail but leave behind an 'invalid' index"), and Alembic has already committed the
column ("the database transaction preceding the block is unconditionally committed", Alembic
runtime docs, read 31 Dec 2026) while the version stays 0085. So every step runs again safely
(review #262 S1): ``ADD COLUMN IF NOT EXISTS`` (PostgreSQL 16 ALTER TABLE: "If IF NOT EXISTS is
specified and a column already exists with this name, no error is thrown"), a backfill and a
grant that give the same result twice, ``ensure_valid_index`` drops an INVALID index and builds
it again, and the old index is dropped ``IF EXISTS``.

**n2.** ``aws_price_listed.asked_at``: when a caller last fetched the ref itself (a version
switch widening it does not count). A switch widens only refs asked for in the last
``price_source.LISTED_ASKED_DAYS`` days, at most ``MAX_WIDEN_REFS`` of them, the most recently
asked first. Existing records start from their ``fetched_at``, the last time anything fetched
them. The app role may UPDATE it, as ``version`` and ``fetched_at`` (0088).

Revision ID: 0098
Revises: 0085
"""

from cloudoptics.platform.migration_sql import (
    drop_index_concurrently,
    ensure_valid_index,
    run_sql,
)

revision = "0098"
down_revision = "0085"
branch_labels = None
depends_on = None

APP_ROLE = "cloudoptics_app"

INDEX = "aws_price_rate_version_idx"
CREATE = (
    "CREATE INDEX CONCURRENTLY IF NOT EXISTS aws_price_rate_version_idx ON aws_price_rate "
    "(region, service, publication_date DESC, version DESC, fetched_at DESC)"
)
OLD_INDEX = "aws_price_rate_current_idx"
OLD_CREATE = (
    "CREATE INDEX CONCURRENTLY IF NOT EXISTS aws_price_rate_current_idx ON aws_price_rate "
    "(region, service, fetched_at DESC)"
)

UPGRADE = f"""
ALTER TABLE aws_price_listed ADD COLUMN IF NOT EXISTS asked_at timestamptz NOT NULL DEFAULT now();
UPDATE aws_price_listed SET asked_at = fetched_at;
GRANT UPDATE (asked_at) ON aws_price_listed TO {APP_ROLE};
"""

DOWNGRADE = """
ALTER TABLE aws_price_listed DROP COLUMN IF EXISTS asked_at;
"""


def upgrade() -> None:
    run_sql(UPGRADE)
    ensure_valid_index(INDEX, CREATE)
    drop_index_concurrently(OLD_INDEX)


def downgrade() -> None:
    ensure_valid_index(OLD_INDEX, OLD_CREATE)
    drop_index_concurrently(INDEX)
    run_sql(DOWNGRADE)

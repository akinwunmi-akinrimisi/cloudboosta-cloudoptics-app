"""4c-RULES (ADR-031): an index for each account's newest bill day (review of #224, round 4).

``newest_bill_days`` reads each account's newest day in ``cost_resource_daily``, leaving out
disconnected connections. Grouped over the table it is a scan of every row of the workspace
(6.8 s on 4.8 million rows in the review). This index orders the rows by account and
connection, then day, so the query walks the distinct account and connection pairs (each one
the next row after the last pair) and reads each pair's newest day from the end of its range:
a few index reads per pair, not one per bill line. ``cost_daily`` has an index by account and
day, but it is not the same day: it holds every bill line, while ``cost_resource_daily`` holds
only usage lines with a resource ID and an account, so an account's newest day can differ
between the two.

Built ``CONCURRENTLY`` outside the migration's transaction (``ensure_valid_index``, as 0070):
the table is the largest of the bill tables and a plain build would block the daily ingest. A
cancelled build leaves the index INVALID; a re-run drops and builds it again. ``BUILD_TIMEOUT``
is 15 minutes, as for 0070.

Alembic, "Runtime Objects", ``MigrationContext.autocommit_block`` (https://alembic.sqlalchemy.
org/en/latest/api/runtime.html, read 30 Dec 2026): "Enter an "autocommit" block, for databases
that support AUTOCOMMIT isolation levels. This special directive is intended to support the
occasional database DDL or system operation that specifically has to be run outside of any kind
of transaction block." and "the database transaction preceding the block is unconditionally
committed"; ``env.py`` runs each migration in its own transaction
(``transaction_per_migration=True``), as the same page advises.

PostgreSQL 16, "CREATE INDEX", Building Indexes Concurrently (https://www.postgresql.org/docs/
16/sql-createindex.html#SQL-CREATEINDEX-CONCURRENTLY, read 30 Dec 2026): "PostgreSQL supports
building indexes without locking out writes." and "If a problem arises while scanning the
table, such as a deadlock or a uniqueness violation in a unique index, the CREATE INDEX command
will fail but leave behind an "invalid" index." and "The recommended recovery method in such
cases is to drop the index and try again to perform CREATE INDEX CONCURRENTLY." PostgreSQL 16,
"WITH Queries", Recursive Queries (https://www.postgresql.org/docs/16/queries-with.html, read
30 Dec 2026), for the walk over the pairs: "Using RECURSIVE, a WITH query can refer to its own
output."

Revision ID: 0093
Revises: 0086
"""

from cloudoptics.platform.migration_sql import drop_index_concurrently, ensure_valid_index

revision = "0093"
down_revision = "0086"
branch_labels = None
depends_on = None

INDEX = "cost_resource_daily_newest_day_idx"
CREATE = (
    "CREATE INDEX CONCURRENTLY IF NOT EXISTS cost_resource_daily_newest_day_idx "
    "ON cost_resource_daily "
    "(tenant_id, provider, provider_account_id, connection_id, usage_date)"
)
BUILD_TIMEOUT = "15min"


def upgrade() -> None:
    ensure_valid_index(INDEX, CREATE, timeout=BUILD_TIMEOUT)


def downgrade() -> None:
    drop_index_concurrently(INDEX)

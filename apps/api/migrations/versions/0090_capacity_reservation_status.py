"""Capacity Reservation status and type on the per-resource bill rows (PRD v2 4c-RULES,
review of PR #235: B2).

``cost_resource_daily`` gains ``capacity_reservation_status`` and
``capacity_reservation_type``: the CUR 2.0 columns ``capacity_reservation_capacity_reservation
_status`` (Reserved, Cancelling, Used, Unused) and ``..._type`` (ODCR, EC2 CapacityBlocks for
ML) of the row's bill lines, distinct values sorted and comma-separated; null unless every line
of the row has one (CUR 2.0 capacity reservation columns, docs.aws.amazon.com/cur/latest/
userguide/table-dictionary-cur2-capacity-reservation.html, read 25 Dec 2026). Rule
R22_unused_capacity_reservation fails closed on null, on Cancelling and on Capacity Blocks.

Both are nullable text with no default: PostgreSQL adds them without rewriting the table ("If
no DEFAULT is specified, NULL is used. In neither case is a rewrite of the table required.",
postgresql.org/docs/16/sql-altertable.html, read 25 Dec 2026), so the ACCESS EXCLUSIVE lock is
held only for the catalogue change. No backfill: rows loaded before this read null, and R22
says nothing for them until the month is loaded again.

**If the lock times out** (an ingest held the table for over 10 s), the migration fails and
nothing is changed; re-run it as for 0062.

Revision ID: 0090
Revises: 0083
"""

from cloudoptics.platform.migration_sql import run_sql

revision = "0090"
down_revision = "0083"
branch_labels = None
depends_on = None

UPGRADE = """
SET LOCAL lock_timeout = '10s';
ALTER TABLE cost_resource_daily
  ADD COLUMN capacity_reservation_status text,
  ADD COLUMN capacity_reservation_type text;
"""

DOWNGRADE = """
SET LOCAL lock_timeout = '10s';
ALTER TABLE cost_resource_daily
  DROP COLUMN IF EXISTS capacity_reservation_type,
  DROP COLUMN IF EXISTS capacity_reservation_status;
"""


def upgrade() -> None:
    run_sql(UPGRADE)


def downgrade() -> None:
    run_sql(DOWNGRADE)

"""The back-test's bill index and the read-limit marker (judges follow-ups, ADR-024 §8).

1. A byte-wise index for "this resource id or a qualified one" on ``cost_resource_daily``.

The back-test (judge (b), ADR-024 §8) looks for a Lambda function's lines under its ARN or a
qualified ARN (``<arn>:<version or alias>``, costjoin rule 1). ``starts_with`` and ``LIKE`` can't
use ``cost_resource_daily_resource_idx`` (0024): that index is in the database's collation, and
under ``en_US.UTF-8`` the order of ``<arn>:`` .. ``<arn>;`` is not the byte order, so a range on
it would be wrong. This index is ``text_pattern_ops`` (byte-wise ``~>=~`` and ``~<~``, and ``=``),
so the range ``resource_id ~>=~ arn || ':' AND resource_id ~<~ arn || ';'`` is read from it.

Built ``CONCURRENTLY`` outside the migration's transaction (``ensure_valid_index``, as 0060):
the table is the largest of the bill tables and a plain build would block the daily ingest. A
cancelled build leaves the index INVALID; a re-run drops and builds it again. The build gets
``BUILD_TIMEOUT`` (15 minutes) instead of the helper's 5: a large table whose build passes
5 minutes would fail on every retry (each one starts again from nothing), while 15 minutes still
fits the staging deploy's 20-minute wait for the release to go active.

PostgreSQL 16, "Operator Classes and Operator Families" (https://www.postgresql.org/docs/16/
indexes-opclass.html, read 22 Dec 2026): "The operator classes text_pattern_ops ... support
B-tree indexes on the types text ... The difference from the default operator classes is that
the values are compared strictly character by character rather than according to the
locale-specific collation rules."

2. ``map_cw_budget.counts_skipped``: the profile job left the Auto Scaling group counts read
only for the back-test out of that month's plan, because it needed more than the accepted read
limit (follow-up A never raises it). The back-test then says "over the read limit", whose fix
is raising the limit, instead of "turn on group metrics".

Revision ID: 0070
Revises: 0069
"""

from cloudoptics.platform.migration_sql import (
    drop_index_concurrently,
    ensure_valid_index,
    run_sql,
)

revision = "0070"
down_revision = "0069"
branch_labels = None
depends_on = None

INDEX = "cost_resource_daily_resource_pattern_idx"
CREATE = (
    "CREATE INDEX CONCURRENTLY IF NOT EXISTS cost_resource_daily_resource_pattern_idx "
    "ON cost_resource_daily "
    "(tenant_id, provider_account_id, resource_id text_pattern_ops, usage_date)"
)


BUILD_TIMEOUT = "15min"
ADD_MARKER = """
ALTER TABLE map_cw_budget ADD COLUMN IF NOT EXISTS counts_skipped boolean NOT NULL DEFAULT false;
"""
DROP_MARKER = """
ALTER TABLE map_cw_budget DROP COLUMN IF EXISTS counts_skipped;
"""


def upgrade() -> None:
    run_sql(ADD_MARKER)
    ensure_valid_index(INDEX, CREATE, timeout=BUILD_TIMEOUT)


def downgrade() -> None:
    drop_index_concurrently(INDEX)
    run_sql(DROP_MARKER)

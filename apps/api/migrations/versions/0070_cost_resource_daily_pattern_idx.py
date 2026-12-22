"""A byte-wise index for "this resource id or a qualified one" on ``cost_resource_daily``.

The back-test (judge (b), ADR-024 §8) looks for a Lambda function's lines under its ARN or a
qualified ARN (``<arn>:<version or alias>``, costjoin rule 1). ``starts_with`` and ``LIKE`` can't
use ``cost_resource_daily_resource_idx`` (0024): that index is in the database's collation, and
under ``en_US.UTF-8`` the order of ``<arn>:`` .. ``<arn>;`` is not the byte order, so a range on
it would be wrong. This index is ``text_pattern_ops`` (byte-wise ``~>=~`` and ``~<~``, and ``=``),
so the range ``resource_id ~>=~ arn || ':' AND resource_id ~<~ arn || ';'`` is read from it.

Built ``CONCURRENTLY`` outside the migration's transaction (``ensure_valid_index``, as 0060):
the table is the largest of the bill tables and a plain build would block the daily ingest. A
cancelled build leaves the index INVALID; a re-run drops and builds it again.

PostgreSQL 16, "Operator Classes and Operator Families" (https://www.postgresql.org/docs/16/
indexes-opclass.html, read 22 Dec 2026): "The operator classes text_pattern_ops ... support
B-tree indexes on the types text ... The difference from the default operator classes is that
the values are compared strictly character by character rather than according to the
locale-specific collation rules."

Revision ID: 0070
Revises: 0069
"""

from cloudoptics.platform.migration_sql import drop_index_concurrently, ensure_valid_index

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


def upgrade() -> None:
    ensure_valid_index(INDEX, CREATE)


def downgrade() -> None:
    drop_index_concurrently(INDEX)

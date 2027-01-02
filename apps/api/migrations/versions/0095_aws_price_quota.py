"""PRICE-QUOTA (review #262 RN3): ``aws_price_quota``, one row per AWS API quota that every
process shares; today one row, GetProducts in us-east-1 (``price_source.GET_PRODUCTS_QUOTA``).

AWS throttles GetProducts "by using a token bucket scheme" (bucket 10, refill 5 a second), and
"These quotas are per AWS account on a per Region basis" (AWS Billing and Cost Management
quotas, https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/billing-limits.html, read
1 Jan 2027). Each price job had its own bucket, so two jobs (or two workers) could call 20 at
once. ``price_source.SharedBucket`` now reserves each call's start on this row in one statement
(``TAKE_QUOTA``): ``next_at`` is when the bucket is next empty at the sustained rate (the
generic cell rate algorithm). The statement is atomic: under READ COMMITTED a second updater of
the row "will wait for the first updating transaction to commit or roll back" and then
"proceeds with its operation using the updated version of the row" (PostgreSQL 16, 13.2.1
Read Committed Isolation Level, read 1 Jan 2027). Its row lock is held until that one
statement's transaction commits; the caller sleeps with no connection held.

Public state like 0064's ``aws_price_rate``: no ``tenant_id``, no row-level security
(``tests/test_rls_lint.py`` ``SHARED_TABLES``). The app role may SELECT and INSERT it and UPDATE
``next_at``; it cannot delete a row or rename a quota. Only ``costmap/price_source.py`` writes it
(``test_only_worker_modules_write_price_tables``).

Revision ID: 0095
Revises: 0097
"""

from cloudoptics.platform.migration_sql import run_sql

revision = "0095"
down_revision = "0097"
branch_labels = None
depends_on = None

APP_ROLE = "cloudoptics_app"

UPGRADE = f"""
CREATE TABLE aws_price_quota (
  quota   text PRIMARY KEY CHECK (quota ~ '^[A-Za-z0-9:.-]{{1,64}}$'),
  next_at timestamptz NOT NULL
);
GRANT SELECT, INSERT ON aws_price_quota TO {APP_ROLE};
GRANT UPDATE (next_at) ON aws_price_quota TO {APP_ROLE};
"""

DOWNGRADE = """
DROP TABLE IF EXISTS aws_price_quota;
"""


def upgrade() -> None:
    run_sql(UPGRADE)


def downgrade() -> None:
    run_sql(DOWNGRADE)

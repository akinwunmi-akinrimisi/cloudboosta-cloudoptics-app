"""Cost map S5b PR 9 (plan Task 27): each option row's review, and the report's label legend.

- ``map_option_eval.decision_key`` and ``review``: ``deploy_reviews.sync_report`` fills them in
  the report's own transaction, from the same decision as the customer pack (review I5): a
  recommended option that needs review is ``approved`` when its review is approved under its
  current decision key, ``rejected`` while Cloudboosta's rejection stands under it (#192
  review), else ``pending``; every other row keeps NULL. The customer routes hide
  a pending row's numbers, and the staff route refuses an approval whose key no longer matches
  the latest report's row (a stale approval). The app role may update these two columns only.
- ``map_report.legend``: the report's labels and the ids they stand for (``report.labels``),
  so the report can say which part each label is when real names are off. The model never
  reads it.

No data is backfilled: older rows keep NULL, which the routes read as "being checked" for a
recommended option that needs review, so nothing is shown that wasn't approved. With no UPDATE
here, FORCE ROW LEVEL SECURITY needs no lifting.

0073 is Task 37's (another branch): whichever of the two merges second takes the other as its
``down_revision``; the numbers stay.

Revision ID: 0074
Revises: 0072
"""

from cloudoptics.platform.migration_sql import run_sql

revision = "0074"
down_revision = "0072"
branch_labels = None
depends_on = None

APP_ROLE = "cloudoptics_app"

UPGRADE = f"""
ALTER TABLE map_option_eval
  ADD COLUMN decision_key bytea
    CHECK (decision_key IS NULL OR octet_length(decision_key) = 32),
  ADD COLUMN review text CHECK (review IN ('pending', 'approved', 'rejected'));
GRANT UPDATE (decision_key, review) ON map_option_eval TO {APP_ROLE};
ALTER TABLE map_report ADD COLUMN legend jsonb;
"""

DOWNGRADE = f"""
REVOKE UPDATE (decision_key, review) ON map_option_eval FROM {APP_ROLE};
ALTER TABLE map_option_eval DROP COLUMN review, DROP COLUMN decision_key;
ALTER TABLE map_report DROP COLUMN legend;
"""


def upgrade() -> None:
    run_sql(UPGRADE)


def downgrade() -> None:
    run_sql(DOWNGRADE)

"""The workspace settings each recommendation was found under (SETTINGS-FINGERPRINT, ADR-031
"Own checks and the workspace's settings").

``recommendation`` gains ``settings_fingerprint``: a digest of only the workspace settings the
row's rule reads to decide what it finds (``recommendations.verification.RULE_READS``,
``settings_fingerprint``), stamped by the analysis run each time the rule stores the row. A row
whose fingerprint differs from the settings now was found under other settings: that the rule
no longer finds it says nothing about a fix, and verification reads it as a rule change
(evidence only, otherwise ``expired`` with check ``settings_changed``).

Nullable text with no default and no backfill: a row stored before this reads NULL and is
decided exactly as before (no expiry on deploy); the next run that finds it stamps it.
PostgreSQL adds such a column without rewriting the table ("If no DEFAULT is specified, NULL
is used. In neither case is a rewrite of the table required.",
postgresql.org/docs/16/sql-altertable.html, read 1 Jan 2027), so the ACCESS EXCLUSIVE lock is
held only for the catalogue change. Row level security and the app role's grants are the
table's (0009: ``GRANT SELECT, INSERT, UPDATE, DELETE``, ``FORCE ROW LEVEL SECURITY``), so the
column has them with no statement of its own.

**If the lock times out** (a run or the daily check held the table for over 10 s), the
migration fails and nothing is changed; re-run it as for 0062.

Revision ID: 0100
Revises: 0097
"""

from cloudoptics.platform.migration_sql import run_sql

revision = "0100"
down_revision = "0097"
branch_labels = None
depends_on = None

UPGRADE = """
SET LOCAL lock_timeout = '10s';
ALTER TABLE recommendation ADD COLUMN settings_fingerprint text;
"""

DOWNGRADE = """
SET LOCAL lock_timeout = '10s';
ALTER TABLE recommendation DROP COLUMN IF EXISTS settings_fingerprint;
"""


def upgrade() -> None:
    run_sql(UPGRADE)


def downgrade() -> None:
    run_sql(DOWNGRADE)

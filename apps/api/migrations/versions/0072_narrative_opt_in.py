"""Cost map S5b PR 9 (plan Task 26, #187 review fix round 1, 5): Claude's wording is opt-in.

``tenant.narrative_enabled`` (0071) defaulted to true. Sending a workspace's evidence pack to
Anthropic is now something its admin turns on: the column defaults to false, and every existing
workspace is set to false (none had wording yet: the global switch, ``narrative_enabled`` in
the settings, is off). ``narrative_real_names`` already defaulted to false. 0071 is deployed and
stays as it is.

``tenant`` is FORCE ROW LEVEL SECURITY (0001), and the schema owner on the managed cluster is
no superuser and has no BYPASSRLS, so the policies apply to it and, with no workspace set, it
sees no rows: the UPDATE runs with FORCE lifted, inside the migration's transaction, and FORCE
is put back straight after (the 0024 pattern; review #187 fix round 2).

The downgrade puts the old default back; it can't tell which workspaces had the switch on
before, so it leaves the rows as they are.

Revision ID: 0072
Revises: 0071
"""

from cloudoptics.platform.migration_sql import run_sql

revision = "0072"
down_revision = "0071"
branch_labels = None
depends_on = None

UPGRADE = """
ALTER TABLE tenant ALTER COLUMN narrative_enabled SET DEFAULT false;
-- The schema owner is subject to the forced policies: lift them for the backfill only (0024).
ALTER TABLE tenant NO FORCE ROW LEVEL SECURITY;
UPDATE tenant SET narrative_enabled = false WHERE narrative_enabled;
ALTER TABLE tenant FORCE ROW LEVEL SECURITY;
"""

DOWNGRADE = """
ALTER TABLE tenant ALTER COLUMN narrative_enabled SET DEFAULT true;
"""


def upgrade() -> None:
    run_sql(UPGRADE)


def downgrade() -> None:
    run_sql(DOWNGRADE)

"""A split override is kept when the customer goes back to the default rule (review of #149).

``map_split_override.mode``: ``custom`` (the stored shares apply) or ``rule`` (the default
rule applies; the row stays so ``version`` keeps counting). Before this, "Use the default
rule" deleted the row, so the next custom split started again at version 1 and a save made
against the earlier version 1 passed the optimistic-concurrency check and overwrote it.
Existing rows are all custom splits.

Revision ID: 0058
Revises: 0057
"""

from cloudoptics.platform.migration_sql import run_sql

revision = "0058"
down_revision = "0057"
branch_labels = None
depends_on = None

UPGRADE = """
ALTER TABLE map_split_override
  ADD COLUMN mode text NOT NULL DEFAULT 'custom' CHECK (mode IN ('custom', 'rule'));
"""

# Going back, a row in mode 'rule' would read as a custom split: remove those rows (the
# default rule then applies, as it did before 0058).
DOWNGRADE = """
DELETE FROM map_split_override WHERE mode = 'rule';
ALTER TABLE map_split_override DROP COLUMN IF EXISTS mode;
"""


def upgrade() -> None:
    run_sql(UPGRADE)


def downgrade() -> None:
    run_sql(DOWNGRADE)

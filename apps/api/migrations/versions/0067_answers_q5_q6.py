"""Cost map S5b: questions 5 and 6 on the application's answers (ADR-024 §6.4, A3; plan Task 22).

- ``map_group_answer.replaceable``: Q-A5, "Can any running copy of this app be replaced at any
  moment without losing data?" (``yes``, ``no``, ``dont_know``; null = not answered).
- ``map_group_answer.first_request_delay``: Q-A6, "Can users wait about a second on the first
  request after a quiet spell?" (same values).

No new table: ``map_group_answer`` already has ``tenant_id``, RLS ENABLE + FORCE and its policy
(0054), and the app role's table-wide UPDATE covers the new columns.

Numbered 0067, not the plan's 0068: PR 8 merges before PR 7 (Task 20, the plan's 0067), which
renumbers on rebase (S39).

Revision ID: 0067
Revises: 0066
"""

from cloudoptics.platform.migration_sql import run_sql

revision = "0067"
down_revision = "0066"
branch_labels = None
depends_on = None

UPGRADE = """
ALTER TABLE map_group_answer
  ADD COLUMN replaceable text CHECK (replaceable IN ('yes', 'no', 'dont_know')),
  ADD COLUMN first_request_delay text CHECK (first_request_delay IN ('yes', 'no', 'dont_know'));
"""

DOWNGRADE = """
ALTER TABLE map_group_answer DROP COLUMN IF EXISTS first_request_delay,
  DROP COLUMN IF EXISTS replaceable;
"""


def upgrade() -> None:
    run_sql(UPGRADE)


def downgrade() -> None:
    run_sql(DOWNGRADE)

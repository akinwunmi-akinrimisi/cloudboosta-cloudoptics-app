"""Cost map S5b PR 11b (3d-37b): each drift row keeps its last 28 margins.

- ``map_drift_state.margins``: the margins of the item's last readings, oldest first, at most
  28 (``rank.LONG_WINDOW``; ``drift.step`` keeps them across a run restart when the gap was
  the workload's, and a gap only the item had, more than ``drift.WINDOW_GAP_DAYS`` days without
  a step or an N5 reset empty them). Two crossed options swap at the report boundary only
  when the rival's mean over the last seven beats the incumbent's by ``rank.SWAP_GAP`` and
  its mean over the incumbent's last 28 (fewer while its window fills; the rival waits until
  it has as many) beats the incumbent's by ``rank.LONG_BAND`` (ADR-024 X16 1(d), rounds 5 and
  6, and the round 6 verify): a
  weekly traffic cycle averages out over a week of readings, a fortnightly, 4-weekly or
  month-end one over four weeks, where the last margin alone flipped the recommendation twice
  a week and the week's mean twice a cycle. ``last_margin`` stays (the route shows it) and is
  the window's last element.
- ``numeric(8, 5)[]`` like ``last_margin``; the CHECK holds the window's length and refuses a
  NULL element (``array_position`` finds NULL: it compares with IS NOT DISTINCT FROM).

No backfill: a row written before this has an empty window, so a crossed rival can't replace a
crossed incumbent until the incumbent has seven new readings and the rival as many as the
incumbent, up to 28 (fail closed: the incumbent stays). A
constant default adds the column without rewriting the table (PostgreSQL 11 and later). The
app role already has UPDATE on the whole table (0073).

Revision ID: 0082
Revises: 0075 (main's head at f84f875, #195: 0077 -> 0080 -> 0078 -> 0081 -> 0096 -> 0075)
"""

from cloudoptics.platform.migration_sql import run_sql

revision = "0082"
down_revision = "0075"
branch_labels = None
depends_on = None

UPGRADE = """
ALTER TABLE map_drift_state
  ADD COLUMN margins numeric(8, 5)[] NOT NULL DEFAULT '{}'
    CONSTRAINT map_drift_state_margins_window
    CHECK (cardinality(margins) <= 28 AND array_position(margins, NULL) IS NULL);
"""

DOWNGRADE = """
ALTER TABLE map_drift_state DROP COLUMN IF EXISTS margins;
"""


def upgrade() -> None:
    run_sql(UPGRADE)


def downgrade() -> None:
    run_sql(DOWNGRADE)

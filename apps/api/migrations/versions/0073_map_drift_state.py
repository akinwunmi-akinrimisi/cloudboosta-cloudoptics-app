"""Cost map S5b.9: the daily drift check's state (ADR-024 §7, §9; plan Task 37, X8).

- ``map_drift_state``: one row per (connection, workload, item) the drift check has followed
  (the latest report's top three alternatives of each workload, any waiting for its saving to
  hold, and any it withdrew); a row stays until its item is really gone. ``option_id`` is the
  item id (``<option>`` or ``<option>/<variant>``, ``report.pack.plan_item_id``), so the
  variant is in it. ``state``, ``days_in_state``, ``last_margin`` (numeric(8, 5), the margin
  quantised once, half even) and ``since`` are ADR-024 §9's; ``shown`` (recommended in a ready
  report since its last crossing: sticky) and ``withdraw_days`` (consecutive days at or below
  zero while shown; 14 withdraws it) are the plan's additions. ``updated_at`` is the last
  reading and ``data_end`` the end of the profile window it read (PR 11 fix round 1): a second
  run on the same day, or on the same data, changes nothing (the job's upsert is guarded on
  both), and a run restarts after more than two days without one.
- The primary key leads with the tenant and connection, so the job's and the route's reads
  (one connection's workloads) are index scans (S14). Rows go with their connection (ON DELETE
  CASCADE) and their workspace.
- RLS is ENABLE + FORCE with the tenant policy; the app role is not the owner, and new
  tables start empty, so nothing needs FORCE lifted here.

Revision ID: 0073
Revises: 0074 (#192, Task 27, merged first)
"""

from cloudoptics.platform.migration_sql import run_sql

revision = "0073"
down_revision = "0074"
branch_labels = None
depends_on = None

APP_ROLE = "cloudoptics_app"

UPGRADE = f"""
CREATE TABLE map_drift_state (
  tenant_id      uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  connection_id  uuid NOT NULL,
  workload_id    text NOT NULL CHECK (workload_id ~ '^w-[0-9a-f]{{16}}$'),
  option_id      text NOT NULL CHECK (char_length(option_id) BETWEEN 1 AND 129),
  state          text NOT NULL CHECK (state IN ('clear', 'watching', 'crossed')),
  days_in_state  integer NOT NULL CHECK (days_in_state >= 0),
  last_margin    numeric(8, 5) NOT NULL,
  since          date NOT NULL,
  shown          boolean NOT NULL DEFAULT false,
  withdraw_days  integer NOT NULL DEFAULT 0 CHECK (withdraw_days >= 0),
  updated_at     timestamptz NOT NULL DEFAULT now(),
  data_end       timestamptz NOT NULL,
  PRIMARY KEY (tenant_id, connection_id, workload_id, option_id),
  FOREIGN KEY (tenant_id, connection_id) REFERENCES cloud_connection (tenant_id, id)
    ON DELETE CASCADE
);

ALTER TABLE map_drift_state ENABLE ROW LEVEL SECURITY;
ALTER TABLE map_drift_state FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON map_drift_state
  USING (tenant_id = app_current_tenant())
  WITH CHECK (tenant_id = app_current_tenant());

GRANT SELECT, INSERT, UPDATE, DELETE ON map_drift_state TO {APP_ROLE};
"""

DOWNGRADE = """
DROP TABLE IF EXISTS map_drift_state;
"""


def upgrade() -> None:
    run_sql(UPGRADE)


def downgrade() -> None:
    run_sql(DOWNGRADE)

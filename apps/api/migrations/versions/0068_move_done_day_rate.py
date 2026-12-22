"""Cost map S5b.5: "Mark as done" and the team day rate (ADR-024 §10, X11; plan Task 20).

- ``map_move_done``: a move of an application's report that the team marked as done, per
  workload. It records only: nothing changes in AWS (AC8). ``actual_engineer_days`` (C1) is
  written by Task 38's change to the done route. Rows go with their application (ON DELETE
  CASCADE). RLS is ENABLE + FORCE with the tenant policy; the app role is not the owner.
- ``tenant.engineer_day_cost`` and ``engineer_day_currency``: the team day rate, set together
  or not at all, with no default (Q11). ``PATCH /v1/tenants/{t}`` sets them (X11).
- ``map_report.day_rate``: the day rate a report used, with the report day's exchange rate
  (``fx.quote``) and its USD value, so a report can be read again exactly as it was worked out.

Revision ID: 0068
Revises: 0067
"""

from cloudoptics.platform.migration_sql import run_sql

revision = "0068"
down_revision = "0067"
branch_labels = None
depends_on = None

APP_ROLE = "cloudoptics_app"

UPGRADE = f"""
CREATE TABLE map_move_done (
  tenant_id            uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  group_id             uuid NOT NULL,
  workload_id          text NOT NULL CHECK (workload_id ~ '^w-[0-9a-f]{{16}}$'),
  move_id              text NOT NULL CHECK (char_length(move_id) <= 16),
  done_by              uuid REFERENCES app_user(id) ON DELETE SET NULL,
  done_at              timestamptz NOT NULL DEFAULT now(),
  actual_engineer_days numeric(6, 2) CHECK (actual_engineer_days >= 0),
  PRIMARY KEY (tenant_id, group_id, workload_id, move_id),
  FOREIGN KEY (tenant_id, group_id) REFERENCES map_group (tenant_id, id) ON DELETE CASCADE
);

ALTER TABLE map_move_done ENABLE ROW LEVEL SECURITY;
ALTER TABLE map_move_done FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON map_move_done
  USING (tenant_id = app_current_tenant())
  WITH CHECK (tenant_id = app_current_tenant());

GRANT SELECT, INSERT, UPDATE, DELETE ON map_move_done TO {APP_ROLE};

ALTER TABLE tenant
  ADD COLUMN engineer_day_cost numeric(12, 2) CHECK (engineer_day_cost > 0),
  ADD COLUMN engineer_day_currency char(3)
    CHECK (engineer_day_currency IN ('USD', 'NGN', 'GBP')),
  ADD CONSTRAINT tenant_engineer_day_rate_both
    CHECK ((engineer_day_cost IS NULL) = (engineer_day_currency IS NULL));

ALTER TABLE map_report
  ADD COLUMN day_rate jsonb CHECK (day_rate IS NULL OR jsonb_typeof(day_rate) = 'object');
"""

DOWNGRADE = """
ALTER TABLE map_report DROP COLUMN IF EXISTS day_rate;
ALTER TABLE tenant DROP CONSTRAINT IF EXISTS tenant_engineer_day_rate_both;
ALTER TABLE tenant DROP COLUMN IF EXISTS engineer_day_currency;
ALTER TABLE tenant DROP COLUMN IF EXISTS engineer_day_cost;
DROP TABLE IF EXISTS map_move_done;
"""


def upgrade() -> None:
    run_sql(UPGRADE)


def downgrade() -> None:
    run_sql(DOWNGRADE)

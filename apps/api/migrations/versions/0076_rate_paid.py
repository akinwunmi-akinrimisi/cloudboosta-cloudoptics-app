"""PRD v2 FXT: the rate the workspace paid, and which basis each person reads.

- ``fx_rate_paid`` (FXT AC2): for each month, the rate the bank or card charged for the cloud
  bill, in the currency the bills are paid in (``tenant.paid_in_currency``), from the
  statement. One row per workspace, currency and month; an admin's new entry for the month
  replaces the old one. ``entered_by`` and ``entered_at`` say who entered it and when, and
  every entry and removal is written to the audit log by the route (before and after), so the
  history stays there. ``entered_by`` is set to NULL when that person's account is erased; the
  audit row keeps the record. FORCE ROW LEVEL SECURITY with the tenant policy, like every
  tenant table (0001), and the data-version triggers (0031): a rate paid changes the
  forecast, costs and reports a cached read returns.
- ``app_user.fx_basis`` (FXT AC3): the basis a person reads the paid-in currency at: rate
  paid, official or market. NULL (everyone at first) means the default: the rate paid where
  the workspace has entered one, else the workspace's basis. The app role may update only
  this column of its own row (the 0041 policy, a column grant as for ``currency`` in 0075).

FXT AC1 (a new workspace's bills are paid in NGN when it is Nigerian and in USD otherwise) is
the API's default (``identity.routes.paid_in_default``), not a column default: the 0075 trigger
still fills ``paid_in_currency`` from ``display_currency`` for a workspace the previous release
inserts during a deploy, so that workspace reads the currency that release chose for it.
Existing workspaces keep the value 0075 carried over (CUR AC9).

Revision ID: 0076
Revises: 0082 (main's head at 71bdde0, #214: 0081 -> 0096 -> 0075 -> 0082)
"""

from cloudoptics.platform.migration_sql import run_sql

revision = "0076"
down_revision = "0082"
branch_labels = None
depends_on = None

APP_ROLE = "cloudoptics_app"

UPGRADE = f"""
CREATE TABLE fx_rate_paid (
  tenant_id  uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  currency   char(3) NOT NULL CHECK (currency ~ '^[A-Z]{{3}}$' AND currency <> 'USD'),
  month      date NOT NULL CHECK (month = date_trunc('month', month)::date),
  rate       numeric(20, 6) NOT NULL CHECK (rate > 0 AND rate < 1000000000),
  entered_by uuid REFERENCES app_user(id) ON DELETE SET NULL,
  entered_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, currency, month)
);
ALTER TABLE fx_rate_paid ENABLE ROW LEVEL SECURITY;
ALTER TABLE fx_rate_paid FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON fx_rate_paid
  USING (tenant_id = app_current_tenant())
  WITH CHECK (tenant_id = app_current_tenant());
GRANT SELECT, INSERT, UPDATE, DELETE ON fx_rate_paid TO {APP_ROLE};

CREATE TRIGGER data_version_ins AFTER INSERT ON fx_rate_paid
  REFERENCING NEW TABLE AS changed FOR EACH STATEMENT EXECUTE FUNCTION data_version_note();
CREATE TRIGGER data_version_upd AFTER UPDATE ON fx_rate_paid
  REFERENCING NEW TABLE AS changed FOR EACH STATEMENT EXECUTE FUNCTION data_version_note();
CREATE TRIGGER data_version_del AFTER DELETE ON fx_rate_paid
  REFERENCING OLD TABLE AS changed FOR EACH STATEMENT EXECUTE FUNCTION data_version_note();

ALTER TABLE app_user ADD COLUMN fx_basis text
  CONSTRAINT app_user_fx_basis_check CHECK (fx_basis IN ('paid', 'official', 'market'));
GRANT UPDATE (fx_basis) ON app_user TO {APP_ROLE};
"""

DOWNGRADE = f"""
REVOKE UPDATE (fx_basis) ON app_user FROM {APP_ROLE};
ALTER TABLE app_user DROP COLUMN IF EXISTS fx_basis;
DROP TABLE IF EXISTS fx_rate_paid;
"""


def upgrade() -> None:
    run_sql(UPGRADE)


def downgrade() -> None:
    run_sql(DOWNGRADE)

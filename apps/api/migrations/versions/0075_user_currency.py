"""PRD v2 CUR: each person's currency, and the workspace currency becomes "bills paid in".

- ``app_user.currency`` (CUR AC2, AC3): USD, NGN or GBP, saved per person on the server.
  Every user starts on USD, existing users included: the column default fills their rows
  (PostgreSQL 11+ stores the default once, no table rewrite). The app role may update only
  this column of its own row (the 0041 column grant and ``app_user_update_self`` policy).
- ``tenant.paid_in_currency`` (CUR AC9, FXT AC1): the workspace setting "display currency" is
  replaced by each person's choice, and its value is kept as the currency the cloud bills are
  paid in. ``tenant`` is FORCE ROW LEVEL SECURITY (0001) and the schema owner on the managed
  cluster is no superuser and has no BYPASSRLS, so the policies apply to it and, with no
  workspace set, it sees no rows: the backfill runs with FORCE lifted inside the migration's
  transaction, and FORCE is put back straight after (0024, 0072).

Expand only (docs/11f §2.4): ``display_currency`` and ``preferred_currency_view`` stay, unused
by this release, so the previous release keeps working during the deploy. The previous release
inserts workspaces with ``display_currency`` only, so a BEFORE INSERT trigger fills
``paid_in_currency`` from it; this release writes both. Dropping the old columns and the trigger
is the contract step, one release later.

Revision ID: 0075
Revises: 0096 (#216; main runs 0074 -> 0073 -> 0077 -> 0080 -> 0078 -> 0081 -> 0096, so the
numbers stay as they are)
"""

from cloudoptics.platform.migration_sql import run_sql

revision = "0075"
down_revision = "0096"
branch_labels = None
depends_on = None

APP_ROLE = "cloudoptics_app"

UPGRADE = f"""
ALTER TABLE app_user ADD COLUMN currency char(3) NOT NULL DEFAULT 'USD'
  CONSTRAINT app_user_currency_check CHECK (currency IN ('USD', 'NGN', 'GBP'));
GRANT UPDATE (currency) ON app_user TO {APP_ROLE};

ALTER TABLE tenant ADD COLUMN paid_in_currency char(3);
CREATE FUNCTION tenant_paid_in_default() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, public, pg_temp AS $$
BEGIN
  NEW.paid_in_currency := coalesce(NEW.paid_in_currency, NEW.display_currency);
  RETURN NEW;
END $$;
CREATE TRIGGER tenant_paid_in_default BEFORE INSERT ON tenant
  FOR EACH ROW EXECUTE FUNCTION tenant_paid_in_default();
-- The schema owner is subject to the forced policies: lift them for the backfill only.
ALTER TABLE tenant NO FORCE ROW LEVEL SECURITY;
UPDATE tenant SET paid_in_currency = display_currency WHERE paid_in_currency IS NULL;
ALTER TABLE tenant FORCE ROW LEVEL SECURITY;
ALTER TABLE tenant ALTER COLUMN paid_in_currency SET NOT NULL,
  ADD CONSTRAINT tenant_paid_in_currency_check CHECK (paid_in_currency ~ '^[A-Z]{{3}}$');
"""

DOWNGRADE = f"""
ALTER TABLE tenant DROP CONSTRAINT IF EXISTS tenant_paid_in_currency_check;
DROP TRIGGER IF EXISTS tenant_paid_in_default ON tenant;
DROP FUNCTION IF EXISTS tenant_paid_in_default();
ALTER TABLE tenant DROP COLUMN IF EXISTS paid_in_currency;
REVOKE UPDATE (currency) ON app_user FROM {APP_ROLE};
ALTER TABLE app_user DROP COLUMN IF EXISTS currency;
"""


def upgrade() -> None:
    run_sql(UPGRADE)


def downgrade() -> None:
    run_sql(DOWNGRADE)

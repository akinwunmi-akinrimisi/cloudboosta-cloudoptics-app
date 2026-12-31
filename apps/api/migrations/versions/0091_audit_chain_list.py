"""The workspaces that have an audit chain, for the daily anchor job (ADR-037).

The daily job (``cloudoptics.audit.anchor``) checks every audit chain and records its head
outside the database. Row-level security shows the app role one workspace's rows at a time, so
the job needs the list of chains first:

- ``audit_chain_tenants()``: the distinct ``tenant_id`` of the workspace rows of
  ``audit_log``, and nothing else, in a transaction marked with the scheduler's scope
  (``app_scheduler()``, 0003); in any other it returns no rows. SECURITY DEFINER with a fixed
  ``search_path``, owned by the table owner, like ``audit_platform_head()`` (0037); only the
  app role may call it. The job then reads and verifies each chain in that workspace's own
  scope.
- ``audit_chains_owner``: FORCE row-level security binds the table owner too (``doadmin`` on
  staging is not a superuser), so the owner, and the function running as it, may read every
  row. The owner can already disable RLS on its own table; this adds no power.

Revision ID: 0091
Revises: 0085
"""

from cloudoptics.platform.migration_sql import run_sql

revision = "0091"
down_revision = "0085"
branch_labels = None
depends_on = None

APP_ROLE = "cloudoptics_app"

UPGRADE = f"""
CREATE FUNCTION audit_chain_tenants() RETURNS SETOF uuid
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
  SELECT DISTINCT tenant_id FROM public.audit_log
  WHERE tenant_id IS NOT NULL AND public.app_scheduler()
$$;
REVOKE ALL ON FUNCTION audit_chain_tenants() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION audit_chain_tenants() TO {APP_ROLE};

DO $$
DECLARE tbl_owner name := (SELECT tableowner FROM pg_tables
                       WHERE schemaname = 'public' AND tablename = 'audit_log');
BEGIN
  EXECUTE format('ALTER FUNCTION audit_chain_tenants() OWNER TO %I', tbl_owner);
  EXECUTE format('CREATE POLICY audit_chains_owner ON audit_log FOR SELECT TO %I '
                 'USING (true)', tbl_owner);
END $$;
"""

DOWNGRADE = """
DROP POLICY IF EXISTS audit_chains_owner ON audit_log;
DROP FUNCTION IF EXISTS audit_chain_tenants();
"""


def upgrade() -> None:
    run_sql(UPGRADE)


def downgrade() -> None:
    run_sql(DOWNGRADE)

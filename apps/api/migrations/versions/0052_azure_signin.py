"""Connect Azure by signing in (ADR-020, "Connect Azure"): the sign-in states, the short-lived
encrypted sign-in session, the setup log, and a yes/no check for a subscription that another
workspace already reads.

- ``oauth_state.provider`` also allows ``azure``. Two kinds of Azure row, both RLS FORCE like
  every ``oauth_state`` row and both single use:
  - the **state** (as for DigitalOcean): the SHA-256 of the random ``state``, the PKCE verifier
    (encrypted, tenant-bound), 10 minutes;
  - the **session**, made by the callback: the SHA-256 of a new random handle the browser
    keeps, the customer's delegated Resource Manager token in ``token_enc`` (AES-GCM, bound to
    the workspace, ``connectors.crypto``), its directory, what the user picked and the plan
    shown (``detail``), the progress of the apply (``progress``), and ``expires_at`` at most
    15 minutes ahead (sooner if the token expires sooner). Apply clears ``token_enc`` in its
    own committed transaction before the first change in Azure; every purge deletes expired
    rows' tokens at once.
- ``azure_connection.setup_log``: what the sign-in created, call by call, shown to the
  customer (no token, no code).
- ``connection_account_taken(provider, account)``: true when another workspace has that
  account verified and connected (ADR-017). SECURITY DEFINER with a fixed ``search_path``: it
  returns a boolean only, and the sign-in calls it only for a subscription or billing account
  the user's own Azure sign-in has just listed.
- ``purge_signin_tokens()``: wipes every expired session's token and deletes day-old rows, in
  every workspace (SECURITY DEFINER, no arguments; the 5-minute job calls it).

Revision ID: 0052
Revises: 0051
"""

from cloudoptics.platform.migration_sql import run_sql

revision = "0052"
down_revision = "0051"
branch_labels = None
depends_on = None

APP_ROLE = "cloudoptics_app"

UPGRADE = f"""
ALTER TABLE oauth_state DROP CONSTRAINT IF EXISTS oauth_state_provider_check;
ALTER TABLE oauth_state ADD CONSTRAINT oauth_state_provider_check
  CHECK (provider IN ('digitalocean', 'azure'));
ALTER TABLE oauth_state
  ADD COLUMN token_enc bytea,
  ADD COLUMN directory_id text,
  ADD COLUMN detail jsonb,
  ADD COLUMN progress jsonb;
ALTER TABLE oauth_state ADD CONSTRAINT oauth_state_token_check
  CHECK (token_enc IS NULL OR provider = 'azure');
CREATE INDEX oauth_state_token_expiry ON oauth_state (expires_at) WHERE token_enc IS NOT NULL;

ALTER TABLE azure_connection ADD COLUMN setup_log jsonb;

CREATE FUNCTION connection_account_taken(p_provider text, p_account text) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
  SELECT EXISTS (
    SELECT 1 FROM cloud_connection
    WHERE provider = p_provider AND lower(provider_account_id) = lower(p_account)
      AND account_verified_at IS NOT NULL AND status <> 'disconnected'
      AND tenant_id IS DISTINCT FROM nullif(current_setting('app.tenant_id', true), '')::uuid
  )
$$;
REVOKE ALL ON FUNCTION connection_account_taken(text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION connection_account_taken(text, text) TO {APP_ROLE};

CREATE FUNCTION purge_signin_tokens() RETURNS integer
LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
  WITH wiped AS (
    UPDATE oauth_state SET token_enc = NULL
    WHERE token_enc IS NOT NULL AND expires_at <= now() RETURNING 1
  ), gone AS (
    DELETE FROM oauth_state WHERE expires_at < now() - interval '1 day' RETURNING 1
  )
  SELECT (SELECT count(*) FROM wiped)::integer + (SELECT count(*) FROM gone)::integer
$$;
REVOKE ALL ON FUNCTION purge_signin_tokens() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION purge_signin_tokens() TO {APP_ROLE};
"""

DOWNGRADE = """
DROP FUNCTION IF EXISTS purge_signin_tokens();
DROP FUNCTION IF EXISTS connection_account_taken(text, text);
ALTER TABLE azure_connection DROP COLUMN IF EXISTS setup_log;
DELETE FROM oauth_state WHERE provider = 'azure';
DROP INDEX IF EXISTS oauth_state_token_expiry;
ALTER TABLE oauth_state DROP CONSTRAINT IF EXISTS oauth_state_token_check;
ALTER TABLE oauth_state DROP COLUMN IF EXISTS progress, DROP COLUMN IF EXISTS detail,
  DROP COLUMN IF EXISTS directory_id, DROP COLUMN IF EXISTS token_enc;
ALTER TABLE oauth_state DROP CONSTRAINT IF EXISTS oauth_state_provider_check;
ALTER TABLE oauth_state ADD CONSTRAINT oauth_state_provider_check
  CHECK (provider IN ('digitalocean'));
"""


def upgrade() -> None:
    run_sql(UPGRADE)


def downgrade() -> None:
    run_sql(DOWNGRADE)

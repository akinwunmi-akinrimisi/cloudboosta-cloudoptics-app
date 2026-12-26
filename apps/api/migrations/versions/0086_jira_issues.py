"""PRD v2 4b-JIRA (ADR-033): a workspace's Jira Cloud site, and one Jira issue per
recommendation and site.

- ``oauth_state.provider`` also allows ``jira`` (expand only: earlier releases never write it).
  The Jira sign-in uses the same single-use, user-bound, 10-minute state rows as DigitalOcean
  (0048). Atlassian documents no PKCE for OAuth 2.0 (3LO), so ``verifier_enc`` stays NULL.
- ``jira_connection``: at most one per workspace (UNIQUE ``tenant_id``). The access and refresh
  tokens are kept only encrypted (``connectors.crypto``, bound to the workspace, and inside the
  ciphertext to this row and to which token it is). ``token_version`` goes up with every change
  of the tokens, so a renewal is stored only over the tokens it renewed (compare and set).
  ``status`` ``reconnect`` (a renewal Atlassian refused) holds no token at all (CHECK). The sites
  the grant can write to, the chosen site, project and issue type are not secret. Disconnect
  deletes the row.
- ``jira_issue_link``: one per recommendation and Jira site (UNIQUE), so creating the issue twice
  never makes a second one; it is also the outbox row of the job that calls Jira (``queued``,
  ``sending``, ``created`` or ``failed``). It goes with its recommendation (ON DELETE CASCADE).
  ``scheduler_read`` lets the sweep job find queued links in every workspace (read only).

Both tables: RLS ENABLE + FORCE with the tenant policy, like every tenant table. The downgrade
deletes the Jira states with FORCE lifted for the owner inside its transaction (0072, 0075).

Revision ID: 0086
Revises: 0087 (main's head at 73d1bc88: ... 0076 -> 0089 -> 0083 -> 0087)
"""

from cloudoptics.platform.migration_sql import run_sql

revision = "0086"
down_revision = "0087"
branch_labels = None
depends_on = None

APP_ROLE = "cloudoptics_app"

UPGRADE = f"""
ALTER TABLE oauth_state DROP CONSTRAINT IF EXISTS oauth_state_provider_check;
ALTER TABLE oauth_state ADD CONSTRAINT oauth_state_provider_check
  CHECK (provider IN ('digitalocean', 'azure', 'jira'));

CREATE TABLE jira_connection (
  id                 uuid PRIMARY KEY,
  tenant_id          uuid NOT NULL UNIQUE REFERENCES tenant(id) ON DELETE CASCADE,
  status             text NOT NULL CHECK (status IN ('connected', 'reconnect')),
  sites              jsonb NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(sites) = 'array'),
  cloud_id           text CHECK (cloud_id ~ '^[A-Za-z0-9-]{{1,64}}$'),
  site_name          text CHECK (length(site_name) BETWEEN 1 AND 200),
  site_url           text CHECK (site_url ~ '^https://[A-Za-z0-9.-]+$'),
  scope              text NOT NULL DEFAULT '',
  access_enc         bytea,
  refresh_enc        bytea,
  access_expires_at  timestamptz,
  token_version      integer NOT NULL DEFAULT 1 CHECK (token_version > 0),
  project_id         text CHECK (project_id ~ '^[0-9]{{1,20}}$'),
  project_key        text CHECK (project_key ~ '^[A-Z][A-Z0-9_]{{0,99}}$'),
  project_name       text CHECK (length(project_name) BETWEEN 1 AND 200),
  issue_type_id      text CHECK (issue_type_id ~ '^[0-9]{{1,20}}$'),
  issue_type_name    text CHECK (length(issue_type_name) BETWEEN 1 AND 200),
  connected_by       uuid,
  connected_at       timestamptz NOT NULL DEFAULT now(),
  -- When the refresh token was last used (a sign-in or a renewal): Atlassian ends an unused
  -- grant after 90 days.
  last_used_at       timestamptz NOT NULL DEFAULT now(),
  updated_at         timestamptz NOT NULL DEFAULT now(),
  last_error         text CHECK (last_error ~ '^[a-z_]{{1,40}}$'),
  CONSTRAINT jira_connection_tokens CHECK (
    (status = 'connected' AND access_enc IS NOT NULL AND refresh_enc IS NOT NULL
      AND access_expires_at IS NOT NULL)
    OR (status = 'reconnect' AND access_enc IS NULL AND refresh_enc IS NULL
      AND access_expires_at IS NULL)),
  CONSTRAINT jira_connection_site CHECK (
    (cloud_id IS NULL) = (site_url IS NULL) AND (cloud_id IS NULL) = (site_name IS NULL)),
  CONSTRAINT jira_connection_target CHECK (
    (project_id IS NULL) = (issue_type_id IS NULL)
    AND (project_id IS NULL) = (project_key IS NULL)
    AND (project_id IS NULL) = (project_name IS NULL)
    AND (project_id IS NULL) = (issue_type_name IS NULL)
    AND (project_id IS NULL OR cloud_id IS NOT NULL))
);

CREATE TABLE jira_issue_link (
  id                 uuid PRIMARY KEY,
  tenant_id          uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  recommendation_id  uuid NOT NULL REFERENCES recommendation(id) ON DELETE CASCADE,
  cloud_id           text NOT NULL CHECK (cloud_id ~ '^[A-Za-z0-9-]{{1,64}}$'),
  site_url           text NOT NULL CHECK (site_url ~ '^https://[A-Za-z0-9.-]+$'),
  project_id         text NOT NULL CHECK (project_id ~ '^[0-9]{{1,20}}$'),
  issue_type_id      text NOT NULL CHECK (issue_type_id ~ '^[0-9]{{1,20}}$'),
  status             text NOT NULL CHECK (status IN ('queued', 'sending', 'created', 'failed')),
  issue_id           text CHECK (issue_id ~ '^[0-9]{{1,20}}$'),
  issue_key          text CHECK (issue_key ~ '^[A-Z][A-Z0-9_]{{0,99}}-[0-9]{{1,12}}$'),
  issue_url          text CHECK (issue_url ~ '^https://[A-Za-z0-9.-]+/browse/[A-Z][A-Z0-9_]*-[0-9]+$'),
  attempts           integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
  not_before         timestamptz NOT NULL DEFAULT now(),
  error_code         text CHECK (error_code ~ '^[a-z_]{{1,40}}$'),
  requested_by       uuid NOT NULL,
  requested_at       timestamptz NOT NULL DEFAULT now(),
  sending_at         timestamptz,
  created_at         timestamptz,
  CONSTRAINT jira_issue_link_one UNIQUE (tenant_id, recommendation_id, cloud_id),
  CONSTRAINT jira_issue_link_created CHECK (
    (status = 'created') = (issue_id IS NOT NULL)
    AND (issue_id IS NULL) = (issue_key IS NULL)
    AND (issue_id IS NULL) = (issue_url IS NULL)
    AND (issue_id IS NULL) = (created_at IS NULL)),
  -- A failure always says why; a queued link may keep why its last attempt waits (a 429).
  CONSTRAINT jira_issue_link_error CHECK (
    (status = 'failed' AND error_code IS NOT NULL)
    OR (status IN ('sending', 'created') AND error_code IS NULL)
    OR status = 'queued')
);
CREATE INDEX jira_issue_link_due ON jira_issue_link (not_before)
  WHERE status IN ('queued', 'sending');
CREATE INDEX ON jira_issue_link (recommendation_id);

ALTER TABLE jira_connection ENABLE ROW LEVEL SECURITY;
ALTER TABLE jira_connection FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON jira_connection
  USING (tenant_id = app_current_tenant())
  WITH CHECK (tenant_id = app_current_tenant());
GRANT SELECT, INSERT, UPDATE, DELETE ON jira_connection TO {APP_ROLE};

ALTER TABLE jira_issue_link ENABLE ROW LEVEL SECURITY;
ALTER TABLE jira_issue_link FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON jira_issue_link
  USING (tenant_id = app_current_tenant())
  WITH CHECK (tenant_id = app_current_tenant());
CREATE POLICY scheduler_read ON jira_issue_link FOR SELECT USING (app_scheduler());
GRANT SELECT, INSERT, UPDATE, DELETE ON jira_issue_link TO {APP_ROLE};
"""

DOWNGRADE = """
DROP TABLE IF EXISTS jira_issue_link CASCADE;
DROP TABLE IF EXISTS jira_connection CASCADE;
-- FORCE RLS hides every row from a schema owner without BYPASSRLS (the managed cluster's), so
-- the Jira states are deleted with FORCE lifted inside this transaction (0072, 0075).
ALTER TABLE oauth_state NO FORCE ROW LEVEL SECURITY;
DELETE FROM oauth_state WHERE provider = 'jira';
ALTER TABLE oauth_state FORCE ROW LEVEL SECURITY;
ALTER TABLE oauth_state DROP CONSTRAINT IF EXISTS oauth_state_provider_check;
ALTER TABLE oauth_state ADD CONSTRAINT oauth_state_provider_check
  CHECK (provider IN ('digitalocean', 'azure'));
"""


def upgrade() -> None:
    run_sql(UPGRADE)


def downgrade() -> None:
    run_sql(DOWNGRADE)

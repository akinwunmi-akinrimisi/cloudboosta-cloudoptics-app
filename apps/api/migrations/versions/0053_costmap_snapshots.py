"""Application cost map, stage 1 (ADR-023 section 8): access flag, snapshots, nodes.

- ``cloud_connection.map_access``: ``off`` (default), ``requested`` (the stack asked for the
  map role, not yet proven), ``on`` (the role was assumed and ``ec2:DescribeVpcs`` worked) or
  ``lost`` (it worked before and the customer removed it). ``map_checked_at`` is the last check.
  It never changes the connection's status or health: the map role is optional.
- ``map_snapshot``: one discovery run of a connection (status, Regions, per-source coverage).
  Its connection is a composite reference ``(tenant_id, connection_id)``, so it cannot point
  at another workspace's connection even for the table owner.
- ``map_node``: one resource of a snapshot. Keeps the allow-listed attributes only (ADR-023
  section 1), never raw API payloads. Deleted with its snapshot.

RLS: ENABLE + FORCE with the tenant policy on both tables, like every tenant table.
``map_snapshot`` also gets ``scheduler_read`` so the scheduled poll can find snapshots across
workspaces, read-only, as ``cloud_connection`` does (0003).

Revision ID: 0053
Revises: 0052
"""

from cloudoptics.platform.migration_sql import run_sql

revision = "0053"
down_revision = "0052"
branch_labels = None
depends_on = None

APP_ROLE = "cloudoptics_app"

UPGRADE = f"""
-- Lets map_snapshot reference (tenant_id, id): foreign-key checks bypass RLS, so a plain
-- reference to cloud_connection(id) would allow a snapshot of one workspace to point at
-- another workspace's connection (standards S9).
ALTER TABLE cloud_connection
  ADD CONSTRAINT cloud_connection_tenant_id_id_key UNIQUE (tenant_id, id);

ALTER TABLE cloud_connection
  ADD COLUMN map_access text NOT NULL DEFAULT 'off'
    CHECK (map_access IN ('off', 'requested', 'on', 'lost')),
  ADD COLUMN map_checked_at timestamptz;

CREATE TABLE map_snapshot (
  id                uuid PRIMARY KEY,
  tenant_id         uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  connection_id     uuid NOT NULL,
  started_at        timestamptz NOT NULL DEFAULT now(),
  finished_at       timestamptz,
  status            text NOT NULL CHECK (status IN ('running', 'succeeded', 'partial', 'failed')),
  regions           text[] NOT NULL DEFAULT '{{}}',
  coverage          jsonb NOT NULL DEFAULT '{{}}',
  node_count        integer NOT NULL DEFAULT 0,
  collector_version text NOT NULL,
  UNIQUE (tenant_id, id),
  FOREIGN KEY (tenant_id, connection_id) REFERENCES cloud_connection (tenant_id, id)
    ON DELETE CASCADE
);
CREATE INDEX ON map_snapshot (tenant_id, connection_id, started_at DESC);

CREATE TABLE map_node (
  tenant_id   uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  snapshot_id uuid NOT NULL,
  node_id     text NOT NULL,
  kind        text NOT NULL,
  arn         text,
  native_id   text NOT NULL,
  account_id  char(12) NOT NULL,
  region      text,
  az          text,
  vpc_id      text,
  subnet_id   text,
  name        text,
  tags        jsonb NOT NULL DEFAULT '{{}}',
  cfn_stack   text,
  attrs       jsonb NOT NULL DEFAULT '{{}}',
  PRIMARY KEY (snapshot_id, node_id),
  FOREIGN KEY (tenant_id, snapshot_id) REFERENCES map_snapshot (tenant_id, id) ON DELETE CASCADE
);

ALTER TABLE map_snapshot ENABLE ROW LEVEL SECURITY;
ALTER TABLE map_snapshot FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON map_snapshot
  USING (tenant_id = app_current_tenant())
  WITH CHECK (tenant_id = app_current_tenant());
-- The scheduled poll lists snapshots across workspaces, then works in each tenant's scope.
CREATE POLICY scheduler_read ON map_snapshot FOR SELECT USING (app_scheduler());
GRANT SELECT, INSERT, UPDATE, DELETE ON map_snapshot TO {APP_ROLE};

ALTER TABLE map_node ENABLE ROW LEVEL SECURITY;
ALTER TABLE map_node FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON map_node
  USING (tenant_id = app_current_tenant())
  WITH CHECK (tenant_id = app_current_tenant());
GRANT SELECT, INSERT, UPDATE, DELETE ON map_node TO {APP_ROLE};
"""

DOWNGRADE = """
DROP TABLE IF EXISTS map_node;
DROP TABLE IF EXISTS map_snapshot;
ALTER TABLE cloud_connection DROP COLUMN IF EXISTS map_checked_at,
  DROP COLUMN IF EXISTS map_access;
ALTER TABLE cloud_connection DROP CONSTRAINT IF EXISTS cloud_connection_tenant_id_id_key;
"""


def upgrade() -> None:
    run_sql(UPGRADE)


def downgrade() -> None:
    run_sql(DOWNGRADE)

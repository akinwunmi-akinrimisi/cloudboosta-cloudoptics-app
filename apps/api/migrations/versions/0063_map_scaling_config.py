"""Cost map stage S5b.1: scaling settings read with the map role (ADR-024 sections 1 and 9).

- ``map_scaling_config``: one row per node of a snapshot and scaling read (``source``), with
  only the allow-listed response fields (``costmap/scaling.py`` ``ALLOWED_FIELDS``) and how the
  read went (``coverage``, and ``reason`` for a read not made on purpose). Deleted with its
  snapshot, and with its node when a rebuild replaces the synthetic Auto Scaling group nodes
  (the job reads them again after the build).

The primary key leads with ``tenant_id`` and the snapshot reference is composite
``(tenant_id, snapshot_id)``: foreign-key checks bypass RLS, so a plain reference would let a
row of one workspace point at another workspace's snapshot (the pattern of 0053 to 0056). RLS
is ENABLE + FORCE with the tenant policy; the app role is not the owner. No cross-workspace
policy.

Revision ID: 0063
Revises: 0062
"""

from cloudoptics.platform.migration_sql import run_sql

revision = "0063"
down_revision = "0062"
branch_labels = None
depends_on = None

APP_ROLE = "cloudoptics_app"

UPGRADE = f"""
CREATE TABLE map_scaling_config (
  tenant_id   uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  snapshot_id uuid NOT NULL,
  node_id     text NOT NULL,
  source      text NOT NULL CHECK (source IN ('asg', 'asg_policies', 'asg_scheduled',
                'asg_warm_pool', 'asg_activities', 'aas_targets', 'aas_policies',
                'aas_scheduled', 'aas_forecast', 'lambda_scaling')),
  config      jsonb NOT NULL DEFAULT '{{}}'::jsonb CHECK (jsonb_typeof(config) = 'object'),
  coverage    text NOT NULL CHECK (coverage IN ('ok', 'denied', 'not_called',
                'template_too_old')),
  -- Why a read was not made, where that is known ahead of the call (costmap/scaling.py).
  reason      text CHECK (reason IN ('lmi_unknown', 'qualifier_invalid', 'ecs_short_arn',
                'arn_unreadable')),
  fetched_at  timestamptz NOT NULL,
  PRIMARY KEY (tenant_id, snapshot_id, node_id, source),
  CHECK (coverage = 'ok' OR config = '{{}}'::jsonb),
  CHECK (reason IS NULL OR coverage = 'not_called'),
  FOREIGN KEY (tenant_id, snapshot_id) REFERENCES map_snapshot (tenant_id, id) ON DELETE CASCADE,
  FOREIGN KEY (snapshot_id, node_id) REFERENCES map_node (snapshot_id, node_id) ON DELETE CASCADE
);
CREATE INDEX ON map_scaling_config (snapshot_id, node_id);

ALTER TABLE map_scaling_config ENABLE ROW LEVEL SECURITY;
ALTER TABLE map_scaling_config FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON map_scaling_config
  USING (tenant_id = app_current_tenant())
  WITH CHECK (tenant_id = app_current_tenant());
GRANT SELECT, INSERT, UPDATE, DELETE ON map_scaling_config TO {APP_ROLE};
"""

DOWNGRADE = """
DROP TABLE IF EXISTS map_scaling_config;
"""


def upgrade() -> None:
    run_sql(UPGRADE)


def downgrade() -> None:
    run_sql(DOWNGRADE)

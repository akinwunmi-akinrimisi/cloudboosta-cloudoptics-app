"""Application cost map, stage 2 (ADR-023 sections 3, 4 and 8): graph, groups and answers.

- ``map_snapshot.graph_version`` / ``built_at``: the graph rules a snapshot was built with.
  NULL means "not built yet"; the hourly ``costmap.build_sweep`` re-checks those.
- ``map_snapshot.build_attempts`` / ``build_attempted_version`` / ``build_error``: failed
  builds for that graph version, with the error type only (S13). The sweep stops retrying a
  snapshot after ``build.MAX_BUILD_ATTEMPTS`` until the graph version changes.
- ``map_node.subnet_type``: public, private or isolated (VPC User Guide definitions), on
  subnets only. NULL means the route tables could not be read ("couldn't check").
- ``map_edge``: how two nodes of a snapshot connect, with where that came from
  (``provenance``) and the API path that says so (``evidence``).
- ``map_group``: a suggested, confirmed or rejected application of a connection, stored as
  membership rules (``rules``) and keyed across snapshots by ``seed_key``. ``version`` is the
  optimistic-concurrency counter every customer write compares and bumps.
- ``map_membership``: which nodes of a snapshot belong to (``member``) or use
  (``shared_use``) a group, and why (``reason``). ``share`` stays NULL until stage 3.
  ``also_matches`` lists the other confirmed groups whose rules also select the node
  (Review Focus 6): it is never dropped silently. ``confidence`` is set on a ``shared_use``
  found by inference: ``low`` when only a security group admitting itself links them, so
  stage 3 cost splitting can leave it out; NULL for configuration.
- ``map_group_answer``: the four questions per confirmed application (ADR-023 section 4).
- ``map_setting``: the workspace's ordered application and environment tag keys.

Every reference to a parent is composite ``(tenant_id, ...)``: foreign-key checks bypass RLS,
so a plain reference would let a row of one workspace point at another workspace's row (the
pattern of 0053). RLS is ENABLE + FORCE with the tenant policy on all five tables.

``map_snapshot`` gets the ``scheduler_read`` policy that 0053's docstring describes but never
created: the hourly build sweep lists each connection's newest good snapshot across
workspaces, read-only, as the poll lists connections (0003).

``ON DELETE SET NULL (merged_into)`` (a column list) needs PostgreSQL 15 or later; CI, E2E and
staging run 16.

Revision ID: 0054
Revises: 0053
"""

from cloudoptics.platform.migration_sql import run_sql

revision = "0054"
down_revision = "0053"
branch_labels = None
depends_on = None

APP_ROLE = "cloudoptics_app"

UPGRADE = f"""
ALTER TABLE map_snapshot
  ADD COLUMN graph_version text,
  ADD COLUMN built_at timestamptz,
  ADD COLUMN build_attempts integer NOT NULL DEFAULT 0,
  ADD COLUMN build_attempted_version text,
  ADD COLUMN build_error text CHECK (char_length(build_error) <= 200);
ALTER TABLE map_node
  ADD COLUMN subnet_type text CHECK (subnet_type IN ('public', 'private', 'isolated'));

CREATE POLICY scheduler_read ON map_snapshot FOR SELECT USING (app_scheduler());

CREATE TABLE map_edge (
  tenant_id   uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  snapshot_id uuid NOT NULL,
  src         text NOT NULL,
  dst         text NOT NULL,
  kind        text NOT NULL CHECK (kind IN ('routes_to', 'targets', 'attached', 'member_of',
                'invokes', 'dlq', 'allowed', 'uses')),
  provenance  text NOT NULL CHECK (provenance IN ('config', 'derived', 'inferred', 'customer',
                'bill')),
  evidence    text NOT NULL CHECK (char_length(evidence) <= 512),
  confidence  text CHECK (confidence IN ('high', 'medium', 'low')),
  PRIMARY KEY (snapshot_id, src, dst, kind),
  FOREIGN KEY (tenant_id, snapshot_id) REFERENCES map_snapshot (tenant_id, id) ON DELETE CASCADE
);
CREATE INDEX ON map_edge (tenant_id, snapshot_id);

CREATE TABLE map_group (
  id                     uuid PRIMARY KEY,
  tenant_id              uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  connection_id          uuid NOT NULL,
  seed_key               text NOT NULL,
  name                   text NOT NULL CHECK (char_length(name) BETWEEN 1 AND 80),
  suggested_name         text,
  signal                 text NOT NULL CHECK (signal IN ('awsApplication', 'stack', 'tag',
                           'component', 'manual', 'shared')),
  rules                  jsonb NOT NULL,
  status                 text NOT NULL CHECK (status IN ('suggested', 'confirmed', 'rejected')),
  shared                 boolean NOT NULL DEFAULT false,
  edited                 boolean NOT NULL DEFAULT false,
  confirmed_by           uuid REFERENCES app_user(id) ON DELETE SET NULL,
  confirmed_at           timestamptz,
  confirmed_without_edit boolean,
  rejected_by            uuid REFERENCES app_user(id) ON DELETE SET NULL,
  rejected_at            timestamptz,
  merged_into            uuid,
  baseline               text[] NOT NULL DEFAULT '{{}}',
  last_seen_snapshot_id  uuid,
  version                integer NOT NULL DEFAULT 1,
  created_at             timestamptz NOT NULL DEFAULT now(),
  updated_at             timestamptz NOT NULL DEFAULT now(),
  UNIQUE (tenant_id, id),
  UNIQUE (connection_id, seed_key),
  FOREIGN KEY (tenant_id, connection_id) REFERENCES cloud_connection (tenant_id, id)
    ON DELETE CASCADE,
  FOREIGN KEY (tenant_id, merged_into) REFERENCES map_group (tenant_id, id)
    ON DELETE SET NULL (merged_into),
  CHECK (status <> 'confirmed' OR confirmed_at IS NOT NULL),
  CHECK (shared = (signal = 'shared')),
  CHECK (confirmed_without_edit IS NULL
         OR (status = 'confirmed' AND signal NOT IN ('manual', 'shared')))
);
CREATE INDEX ON map_group (tenant_id, connection_id, status);

CREATE TABLE map_membership (
  tenant_id       uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  snapshot_id     uuid NOT NULL,
  group_id        uuid NOT NULL,
  node_id         text NOT NULL,
  role            text NOT NULL CHECK (role IN ('member', 'shared_use')),
  reason          text NOT NULL CHECK (char_length(reason) <= 200),
  share           numeric(6, 5),
  allocation_rule text,
  also_matches    uuid[] NOT NULL DEFAULT '{{}}',
  confidence      text CHECK (confidence IN ('high', 'medium', 'low')),
  PRIMARY KEY (snapshot_id, group_id, node_id),
  FOREIGN KEY (tenant_id, snapshot_id) REFERENCES map_snapshot (tenant_id, id) ON DELETE CASCADE,
  FOREIGN KEY (tenant_id, group_id) REFERENCES map_group (tenant_id, id) ON DELETE CASCADE,
  FOREIGN KEY (snapshot_id, node_id) REFERENCES map_node (snapshot_id, node_id) ON DELETE CASCADE
);
CREATE INDEX ON map_membership (tenant_id, group_id, snapshot_id);

CREATE TABLE map_group_answer (
  group_id    uuid PRIMARY KEY,
  tenant_id   uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  live        text CHECK (live IN ('live', 'pre_launch', 'internal', 'not_used')),
  downtime    text CHECK (downtime IN ('minutes', 'hours', 'day', 'longer')),
  sensitivity text CHECK (sensitivity IN ('public', 'internal', 'personal',
                'payment_or_health')),
  busiest     text CHECK (busiest IN ('business_hours', 'evenings', 'around_the_clock',
                'unknown')),
  busiest_tz  text CHECK (char_length(busiest_tz) <= 64),
  answered_by uuid REFERENCES app_user(id) ON DELETE SET NULL,
  answered_at timestamptz NOT NULL DEFAULT now(),
  CHECK (busiest IS DISTINCT FROM 'business_hours' OR busiest_tz IS NOT NULL),
  FOREIGN KEY (tenant_id, group_id) REFERENCES map_group (tenant_id, id) ON DELETE CASCADE
);

CREATE TABLE map_setting (
  tenant_id    uuid PRIMARY KEY REFERENCES tenant(id) ON DELETE CASCADE,
  app_tag_keys text[] NOT NULL
    DEFAULT ARRAY['app', 'application', 'service', 'project', 'product'],
  env_tag_keys text[] NOT NULL DEFAULT ARRAY['env', 'environment', 'stage'],
  updated_by   uuid REFERENCES app_user(id) ON DELETE SET NULL,
  updated_at   timestamptz NOT NULL DEFAULT now(),
  CHECK (cardinality(app_tag_keys) BETWEEN 1 AND 10 AND cardinality(env_tag_keys) <= 10)
);

ALTER TABLE map_edge ENABLE ROW LEVEL SECURITY;
ALTER TABLE map_edge FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON map_edge
  USING (tenant_id = app_current_tenant())
  WITH CHECK (tenant_id = app_current_tenant());
GRANT SELECT, INSERT, UPDATE, DELETE ON map_edge TO {APP_ROLE};

ALTER TABLE map_group ENABLE ROW LEVEL SECURITY;
ALTER TABLE map_group FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON map_group
  USING (tenant_id = app_current_tenant())
  WITH CHECK (tenant_id = app_current_tenant());
GRANT SELECT, INSERT, UPDATE, DELETE ON map_group TO {APP_ROLE};

ALTER TABLE map_membership ENABLE ROW LEVEL SECURITY;
ALTER TABLE map_membership FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON map_membership
  USING (tenant_id = app_current_tenant())
  WITH CHECK (tenant_id = app_current_tenant());
GRANT SELECT, INSERT, UPDATE, DELETE ON map_membership TO {APP_ROLE};

ALTER TABLE map_group_answer ENABLE ROW LEVEL SECURITY;
ALTER TABLE map_group_answer FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON map_group_answer
  USING (tenant_id = app_current_tenant())
  WITH CHECK (tenant_id = app_current_tenant());
GRANT SELECT, INSERT, UPDATE, DELETE ON map_group_answer TO {APP_ROLE};

ALTER TABLE map_setting ENABLE ROW LEVEL SECURITY;
ALTER TABLE map_setting FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON map_setting
  USING (tenant_id = app_current_tenant())
  WITH CHECK (tenant_id = app_current_tenant());
GRANT SELECT, INSERT, UPDATE ON map_setting TO {APP_ROLE};
"""

DOWNGRADE = """
DROP TABLE IF EXISTS map_setting;
DROP TABLE IF EXISTS map_group_answer;
DROP TABLE IF EXISTS map_membership;
DROP TABLE IF EXISTS map_group;
DROP TABLE IF EXISTS map_edge;
DROP POLICY IF EXISTS scheduler_read ON map_snapshot;
ALTER TABLE map_node DROP COLUMN IF EXISTS subnet_type;
ALTER TABLE map_snapshot DROP COLUMN IF EXISTS build_error,
  DROP COLUMN IF EXISTS build_attempted_version,
  DROP COLUMN IF EXISTS build_attempts,
  DROP COLUMN IF EXISTS built_at,
  DROP COLUMN IF EXISTS graph_version;
"""


def upgrade() -> None:
    run_sql(UPGRADE)


def downgrade() -> None:
    run_sql(DOWNGRADE)

"""Cost map stage S5b.2: workloads, CloudWatch series, profiles and the monthly read limit
(ADR-024 sections 2 and 9; plan Task 6).

- ``map_workload``: one row per workload of a snapshot (``costmap/deploy/workloads.py``), with its
  allocated monthly cost and whether it is over the profiling limit (FQ6: 50 per connection).
  Deleted with its snapshot and with its application. Adds to ADR §9: ``primary_node``,
  ``region`` and ``month_list_usd``, so a stored workload can be read back whole.
- ``map_metric_series``: one row per series (``metric_key``) and period of a connection: hourly
  (tier H, kept 400 days), minute (tier F, kept 15 days) and five-minute (tier F of a CPU on EC2
  basic monitoring, kept 15 days), trimmed in the writing statement.
  ``values`` is ``double precision[]`` with NULL for a missing point, not ADR §9's ``real[]``:
  hourly request counts above 2^24 would lose digits in single precision.
- ``map_profile``: one row per computed profile; the job keeps the last 3 unpinned per workload,
  plus any a report pins (``pinned``, set by the report job from PR 5). Not tied to a snapshot by
  a foreign key: a profile outlives the snapshot it was computed from.
- ``map_cw_budget``: the connection's monthly CloudWatch read limit (Q17, FQ6); ``used_metrics``
  is raised in the same statement as ``aws_api_usage`` (``costmap/cw_reader.py``
  ``RESERVE_CW_SQL``). ``spent_usd`` adds each run's charge priced at run time per Region;
  ``unpriced_metrics`` counts metrics read while no rate was available, so the month's figure is
  shown only when it is whole.
- ``cloud_connection.cw_accepted_at`` / ``cw_accepted_by``: the admin's acceptance of the
  CloudWatch charge (Q14). Nothing is read for a connection until it is set.

Every reference to a parent is composite ``(tenant_id, ...)`` (foreign-key checks bypass RLS).
RLS is ENABLE + FORCE with the tenant policy on all four tables; the app role is not the owner.
No cross-workspace policy: the scheduler tick lists connections through ``cloud_connection``'s
existing ``scheduler_read`` policy and reads everything else inside each workspace's scope.

Revision ID: 0065
Revises: 0064
"""

from cloudoptics.platform.migration_sql import run_sql

revision = "0065"
down_revision = "0064"
branch_labels = None
depends_on = None

APP_ROLE = "cloudoptics_app"

UPGRADE = f"""
ALTER TABLE cloud_connection
  ADD COLUMN cw_accepted_at timestamptz,
  ADD COLUMN cw_accepted_by uuid REFERENCES app_user(id) ON DELETE SET NULL;

CREATE TABLE map_workload (
  tenant_id      uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  snapshot_id    uuid NOT NULL,
  workload_id    text NOT NULL CHECK (workload_id ~ '^w-[0-9a-f]{{16}}$'),
  group_id       uuid NOT NULL,
  kind           text NOT NULL CHECK (kind IN ('asg', 'ec2_set', 'ecs_service', 'eks_cluster',
                   'lambda_fn', 'apprunner_svc', 'static_site', 'db')),
  primary_node   text NOT NULL CHECK (char_length(primary_node) <= 2048),
  region         text NOT NULL CHECK (char_length(region) <= 32),
  node_ids       text[] NOT NULL DEFAULT '{{}}',
  front_door_ids text[] NOT NULL DEFAULT '{{}}',
  data_store_ids text[] NOT NULL DEFAULT '{{}}',
  month_cost_usd numeric(18, 6) NOT NULL,
  month_list_usd numeric(18, 6),
  over_limit     boolean NOT NULL DEFAULT false,
  PRIMARY KEY (tenant_id, snapshot_id, workload_id),
  FOREIGN KEY (tenant_id, snapshot_id) REFERENCES map_snapshot (tenant_id, id) ON DELETE CASCADE,
  FOREIGN KEY (tenant_id, group_id) REFERENCES map_group (tenant_id, id) ON DELETE CASCADE
);
CREATE INDEX ON map_workload (tenant_id, group_id, snapshot_id);

CREATE TABLE map_metric_series (
  tenant_id     uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  connection_id uuid NOT NULL,
  metric_key    text NOT NULL CHECK (char_length(metric_key) <= 1024),
  period_s      integer NOT NULL CHECK (period_s IN (60, 300, 3600)),
  start_at      timestamptz NOT NULL,
  values        double precision[] NOT NULL,
  fetched_at    timestamptz NOT NULL,
  PRIMARY KEY (tenant_id, connection_id, metric_key, period_s),
  CHECK (cardinality(values) <= CASE period_s WHEN 60 THEN 21600 WHEN 300 THEN 4320
    ELSE 9600 END),
  FOREIGN KEY (tenant_id, connection_id) REFERENCES cloud_connection (tenant_id, id)
    ON DELETE CASCADE
);

CREATE TABLE map_profile (
  id                uuid NOT NULL,
  tenant_id         uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  connection_id     uuid NOT NULL,
  workload_id       text NOT NULL,
  snapshot_id       uuid NOT NULL,
  computed_at       timestamptz NOT NULL,
  window_h          tstzrange,
  window_f          tstzrange,
  features          jsonb NOT NULL CHECK (jsonb_typeof(features) = 'object'),
  calibration       jsonb,
  coverage          jsonb NOT NULL CHECK (jsonb_typeof(coverage) = 'object'),
  metrics_requested integer NOT NULL CHECK (metrics_requested >= 0),
  cw_cost_usd       numeric(12, 6),
  cw_price_version  text,
  facts_hash        bytea NOT NULL,
  pinned            boolean NOT NULL DEFAULT false,
  PRIMARY KEY (tenant_id, id),
  FOREIGN KEY (tenant_id, connection_id) REFERENCES cloud_connection (tenant_id, id)
    ON DELETE CASCADE
);
CREATE INDEX ON map_profile (tenant_id, connection_id, workload_id, computed_at DESC);

CREATE TABLE map_cw_budget (
  tenant_id     uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  connection_id uuid NOT NULL,
  month         date NOT NULL CHECK (month = date_trunc('month', month)::date),
  cap_metrics   integer NOT NULL CHECK (cap_metrics > 0),
  used_metrics  integer NOT NULL DEFAULT 0 CHECK (used_metrics >= 0),
  spent_usd     numeric(12, 6) NOT NULL DEFAULT 0 CHECK (spent_usd >= 0),
  unpriced_metrics integer NOT NULL DEFAULT 0 CHECK (unpriced_metrics >= 0),
  paused_at     timestamptz,
  PRIMARY KEY (tenant_id, connection_id, month),
  FOREIGN KEY (tenant_id, connection_id) REFERENCES cloud_connection (tenant_id, id)
    ON DELETE CASCADE
);

ALTER TABLE map_workload ENABLE ROW LEVEL SECURITY;
ALTER TABLE map_workload FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON map_workload
  USING (tenant_id = app_current_tenant())
  WITH CHECK (tenant_id = app_current_tenant());

ALTER TABLE map_metric_series ENABLE ROW LEVEL SECURITY;
ALTER TABLE map_metric_series FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON map_metric_series
  USING (tenant_id = app_current_tenant())
  WITH CHECK (tenant_id = app_current_tenant());

ALTER TABLE map_profile ENABLE ROW LEVEL SECURITY;
ALTER TABLE map_profile FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON map_profile
  USING (tenant_id = app_current_tenant())
  WITH CHECK (tenant_id = app_current_tenant());

ALTER TABLE map_cw_budget ENABLE ROW LEVEL SECURITY;
ALTER TABLE map_cw_budget FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON map_cw_budget
  USING (tenant_id = app_current_tenant())
  WITH CHECK (tenant_id = app_current_tenant());

GRANT SELECT, INSERT, UPDATE, DELETE ON map_workload, map_metric_series, map_profile,
  map_cw_budget TO {APP_ROLE};
"""

DOWNGRADE = """
DROP TABLE IF EXISTS map_cw_budget;
DROP TABLE IF EXISTS map_profile;
DROP TABLE IF EXISTS map_metric_series;
DROP TABLE IF EXISTS map_workload;
ALTER TABLE cloud_connection DROP COLUMN IF EXISTS cw_accepted_by,
  DROP COLUMN IF EXISTS cw_accepted_at;
"""


def upgrade() -> None:
    run_sql(UPGRADE)


def downgrade() -> None:
    run_sql(DOWNGRADE)

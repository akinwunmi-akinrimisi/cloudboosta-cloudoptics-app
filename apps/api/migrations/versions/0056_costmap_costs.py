"""Application cost map, stage 3 (ADR-023 sections 4, 5 and 8): what each resource cost.

- ``map_snapshot`` cost columns: ``cost_version`` (NULL = not costed; the hourly sweep re-costs
  a snapshot costed with an older ``costs.COST_VERSION``), ``costed_at``, ``cost_period``
  (``[start, through]``, the last complete days), ``cost_total_usd`` (the account total for the
  period from ``cost_daily``), ``cost_reconciled`` (the parts add up within 1%) and
  ``cost_stats`` (join counts and bucket totals, never names or tags: owner tests T4 and T9
  read them; plus the node ids of the workspace's own split overrides that are out of date).
- ``cloud_connection.split_export``: does the bill export include AWS split cost allocation
  data (``bcm-data-exports:GetExport``)? NULL = never checked; ``unknown`` = couldn't check.
- ``map_cost``: one row per node, usage group and source (``bill`` or ``aws_split``), plus the
  bucket rows that are not a node (data transfer not tied to a resource, per Region; costs not
  tied to a resource, per charge category; costed but not on the map). Deleted with its
  snapshot. ``(snapshot_id, node_id)`` references the node, so a cost cannot name a node the
  snapshot does not hold.
- ``map_metric_sum``: ALB ``RequestCount`` per target group per cost period, read once through
  the customer's existing resource role (``cloudwatch:GetMetricData``) and cached, so a re-cost
  the same day makes no call (S28). ``request_count`` NULL = couldn't read (``status`` says why).
- ``map_split_override``: the customer's split of one shared resource between applications,
  keyed by the stable node id; ``version`` is its optimistic-concurrency counter.
- ``map_membership``: ``share`` stays in [0, 1] and ``allocation_rule`` is short (it holds
  ``<rule>:<version>``); ``allocation_note`` is the rule's fixed-template explanation shown on
  hover (at most 200 characters).

Every reference to a parent is composite ``(tenant_id, ...)``: foreign-key checks bypass RLS,
so a plain reference would let a row of one workspace point at another workspace's row (the
pattern of 0053 and 0054). RLS is ENABLE + FORCE with the tenant policy on all three tables.
No new cross-workspace policy: the re-cost sweep reads ``map_snapshot`` through the
``scheduler_read`` policy of 0054 and checks bills inside each workspace's own scope.

Revision ID: 0056
Revises: 0055
"""

from cloudoptics.platform.migration_sql import run_sql

revision = "0056"
down_revision = "0055"
branch_labels = None
depends_on = None

APP_ROLE = "cloudoptics_app"

UPGRADE = f"""
ALTER TABLE map_snapshot
  ADD COLUMN cost_version text,
  ADD COLUMN costed_at timestamptz,
  ADD COLUMN cost_period daterange,
  ADD COLUMN cost_total_usd numeric(18, 6),
  ADD COLUMN cost_reconciled boolean,
  ADD COLUMN cost_stats jsonb NOT NULL DEFAULT '{{}}';
ALTER TABLE cloud_connection
  ADD COLUMN split_export text CHECK (split_export IN ('on', 'off', 'unknown')),
  ADD COLUMN split_checked_at timestamptz;
ALTER TABLE map_membership
  ADD COLUMN allocation_note text CHECK (char_length(allocation_note) <= 200),
  ADD CONSTRAINT map_membership_share_check CHECK (share IS NULL OR share BETWEEN 0 AND 1),
  ADD CONSTRAINT map_membership_allocation_rule_check
    CHECK (char_length(allocation_rule) <= 64);

CREATE TABLE map_cost (
  tenant_id        uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  snapshot_id      uuid NOT NULL,
  bucket           text NOT NULL CHECK (bucket IN ('node', 'region_unattributed', 'no_resource',
                     'costed_not_discovered')),
  node_id          text,
  resource_id      text CHECK (char_length(resource_id) <= 2048),
  account_id       char(12),
  region           text,
  service_code     text CHECK (char_length(service_code) <= 64),
  detail           text CHECK (char_length(detail) <= 64),
  usage_type_group text NOT NULL CHECK (usage_type_group IN ('compute', 'storage',
                     'data_processing', 'data_transfer', 'requests', 'other')),
  source           text NOT NULL DEFAULT 'bill' CHECK (source IN ('bill', 'aws_split')),
  first_split_day  date,
  cost_usd         numeric(18, 6) NOT NULL,
  CHECK ((bucket = 'node') = (node_id IS NOT NULL)),
  FOREIGN KEY (tenant_id, snapshot_id) REFERENCES map_snapshot (tenant_id, id) ON DELETE CASCADE,
  FOREIGN KEY (snapshot_id, node_id) REFERENCES map_node (snapshot_id, node_id) ON DELETE CASCADE
);
CREATE INDEX ON map_cost (tenant_id, snapshot_id, bucket);
CREATE INDEX ON map_cost (snapshot_id, node_id);

CREATE TABLE map_metric_sum (
  tenant_id        uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  connection_id    uuid NOT NULL,
  target_group_arn text NOT NULL CHECK (char_length(target_group_arn) <= 2048),
  period           daterange NOT NULL,
  request_count    numeric(24, 0),
  status           text NOT NULL CHECK (status IN ('ok', 'denied', 'no_role', 'over_budget',
                     'error')),
  fetched_at       timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (connection_id, target_group_arn, period),
  FOREIGN KEY (tenant_id, connection_id) REFERENCES cloud_connection (tenant_id, id)
    ON DELETE CASCADE
);

CREATE TABLE map_split_override (
  tenant_id     uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  connection_id uuid NOT NULL,
  node_id       text NOT NULL,
  shares        jsonb NOT NULL,
  version       integer NOT NULL DEFAULT 1,
  updated_by    uuid REFERENCES app_user(id) ON DELETE SET NULL,
  updated_at    timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (connection_id, node_id),
  FOREIGN KEY (tenant_id, connection_id) REFERENCES cloud_connection (tenant_id, id)
    ON DELETE CASCADE
);

ALTER TABLE map_cost ENABLE ROW LEVEL SECURITY;
ALTER TABLE map_cost FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON map_cost
  USING (tenant_id = app_current_tenant())
  WITH CHECK (tenant_id = app_current_tenant());
GRANT SELECT, INSERT, UPDATE, DELETE ON map_cost TO {APP_ROLE};

ALTER TABLE map_metric_sum ENABLE ROW LEVEL SECURITY;
ALTER TABLE map_metric_sum FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON map_metric_sum
  USING (tenant_id = app_current_tenant())
  WITH CHECK (tenant_id = app_current_tenant());
GRANT SELECT, INSERT, UPDATE, DELETE ON map_metric_sum TO {APP_ROLE};

ALTER TABLE map_split_override ENABLE ROW LEVEL SECURITY;
ALTER TABLE map_split_override FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON map_split_override
  USING (tenant_id = app_current_tenant())
  WITH CHECK (tenant_id = app_current_tenant());
GRANT SELECT, INSERT, UPDATE, DELETE ON map_split_override TO {APP_ROLE};
"""

DOWNGRADE = """
DROP TABLE IF EXISTS map_split_override;
DROP TABLE IF EXISTS map_metric_sum;
DROP TABLE IF EXISTS map_cost;
ALTER TABLE map_membership DROP CONSTRAINT IF EXISTS map_membership_allocation_rule_check,
  DROP CONSTRAINT IF EXISTS map_membership_share_check,
  DROP COLUMN IF EXISTS allocation_note;
ALTER TABLE cloud_connection DROP COLUMN IF EXISTS split_checked_at,
  DROP COLUMN IF EXISTS split_export;
ALTER TABLE map_snapshot DROP COLUMN IF EXISTS cost_stats,
  DROP COLUMN IF EXISTS cost_reconciled,
  DROP COLUMN IF EXISTS cost_total_usd,
  DROP COLUMN IF EXISTS cost_period,
  DROP COLUMN IF EXISTS costed_at,
  DROP COLUMN IF EXISTS cost_version;
"""


def upgrade() -> None:
    run_sql(UPGRADE)


def downgrade() -> None:
    run_sql(DOWNGRADE)

"""4b-ALR (ADR-039): an early warning of AWS usage spikes, from hourly CloudWatch usage metrics.

Expand only: three new tenant tables; nothing existing changes.

- ``spike_setting``: one row per workspace with the admin's settings: on or off (off until an
  admin turns it on), the ratio and the dollar floor a spike must pass, quiet hours in the
  workspace's time zone (``tenant.time_zone``; start = end means none) and the most messages a
  local day. The column defaults are the code's (``spikes.detect.DEFAULTS``, tied by a test).
- ``spike_episode``: one row per spike of one line (account, Region, source, item: a Bedrock
  model id, an EC2 vCPU class or a NAT gateway id), from its first hour over the thresholds
  until ``END_HOURS`` complete hours under them (``ended_at``). At most one is open per line (a
  partial UNIQUE index), so two runs cannot open two. Its email lines are ``notification`` rows
  (``spike:<id>``), the email-once rules of ``notifications/once.py``.
- ``spike_check``: per connection, the newest complete hour judged, how the last run went
  (``checked``, ``couldnt_check`` or ``paused`` with a reason key), the metrics it requested, and
  the gaps (lines it couldn't estimate, Regions it couldn't read) as reason keys and AWS ids.

All three: RLS ENABLE + FORCE with the tenant policy, like every tenant table. Episodes and
checks go with their connection (ON DELETE CASCADE), the setting with its workspace.
``spike_setting`` also gets ``scheduler_read``: the hourly ``spikes.poll`` lists the workspaces
that turned the warning on, across workspaces and read-only, so it queues a check for those
only.

Revision ID: 0099
Revises: 0097
"""

from cloudoptics.platform.migration_sql import run_sql

revision = "0099"
down_revision = "0097"
branch_labels = None
depends_on = None

APP_ROLE = "cloudoptics_app"

UPGRADE = f"""
CREATE TABLE spike_setting (
  tenant_id    uuid PRIMARY KEY REFERENCES tenant(id) ON DELETE CASCADE,
  enabled      boolean NOT NULL DEFAULT false,
  ratio        numeric(5, 2) NOT NULL DEFAULT 2.00 CHECK (ratio >= 1.2 AND ratio <= 20),
  floor_usd    numeric(12, 2) NOT NULL DEFAULT 5.00
               CHECK (floor_usd >= 1 AND floor_usd <= 100000),
  quiet_start  smallint NOT NULL DEFAULT 22 CHECK (quiet_start BETWEEN 0 AND 23),
  quiet_end    smallint NOT NULL DEFAULT 7 CHECK (quiet_end BETWEEN 0 AND 23),
  daily_cap    smallint NOT NULL DEFAULT 3 CHECK (daily_cap BETWEEN 1 AND 24),
  updated_by   uuid REFERENCES app_user(id) ON DELETE SET NULL,
  updated_at   timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE spike_episode (
  id                  uuid PRIMARY KEY,
  tenant_id           uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  connection_id       uuid NOT NULL REFERENCES cloud_connection(id) ON DELETE CASCADE,
  account_id          text NOT NULL CHECK (account_id ~ '^[0-9]{{12}}$'),
  region              text NOT NULL CHECK (region ~ '^[a-z0-9-]{{1,32}}$'),
  source              text NOT NULL CHECK (source IN ('bedrock', 'compute', 'nat')),
  item                text NOT NULL CHECK (length(item) BETWEEN 1 AND 256),
  started_at          timestamptz NOT NULL,
  last_spike_at       timestamptz NOT NULL,
  under_hours         smallint NOT NULL DEFAULT 0 CHECK (under_hours >= 0),
  ended_at            timestamptz,
  first_usd           numeric(14, 6) NOT NULL,
  first_baseline_usd  numeric(14, 6) NOT NULL,
  peak_usd            numeric(14, 6) NOT NULL,
  peak_baseline_usd   numeric(14, 6) NOT NULL,
  peak_at             timestamptz NOT NULL,
  created_at          timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT spike_episode_hours CHECK (last_spike_at >= started_at
    AND (ended_at IS NULL OR ended_at > last_spike_at))
);
CREATE UNIQUE INDEX spike_episode_open ON spike_episode
  (tenant_id, connection_id, account_id, region, source, item) WHERE ended_at IS NULL;
CREATE INDEX ON spike_episode (tenant_id, started_at);
CREATE INDEX ON spike_episode (connection_id);

CREATE TABLE spike_check (
  tenant_id      uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  connection_id  uuid NOT NULL REFERENCES cloud_connection(id) ON DELETE CASCADE,
  checked_hour   timestamptz,
  status         text NOT NULL CHECK (status IN ('checked', 'couldnt_check', 'paused')),
  reason         text CHECK (reason ~ '^[a-z_]{{1,40}}$'),
  metrics        integer NOT NULL DEFAULT 0 CHECK (metrics >= 0),
  gaps           jsonb NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(gaps) = 'array'),
  checked_at     timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, connection_id)
);
CREATE INDEX ON spike_check (connection_id);

ALTER TABLE spike_setting ENABLE ROW LEVEL SECURITY;
ALTER TABLE spike_setting FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON spike_setting
  USING (tenant_id = app_current_tenant())
  WITH CHECK (tenant_id = app_current_tenant());
GRANT SELECT, INSERT, UPDATE, DELETE ON spike_setting TO {APP_ROLE};
CREATE POLICY scheduler_read ON spike_setting FOR SELECT USING (app_scheduler());

ALTER TABLE spike_episode ENABLE ROW LEVEL SECURITY;
ALTER TABLE spike_episode FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON spike_episode
  USING (tenant_id = app_current_tenant())
  WITH CHECK (tenant_id = app_current_tenant());
GRANT SELECT, INSERT, UPDATE, DELETE ON spike_episode TO {APP_ROLE};

ALTER TABLE spike_check ENABLE ROW LEVEL SECURITY;
ALTER TABLE spike_check FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON spike_check
  USING (tenant_id = app_current_tenant())
  WITH CHECK (tenant_id = app_current_tenant());
GRANT SELECT, INSERT, UPDATE, DELETE ON spike_check TO {APP_ROLE};
"""

DOWNGRADE = """
DROP TABLE IF EXISTS spike_check CASCADE;
DROP TABLE IF EXISTS spike_episode CASCADE;
DROP TABLE IF EXISTS spike_setting CASCADE;
"""


def upgrade() -> None:
    run_sql(UPGRADE)


def downgrade() -> None:
    run_sql(DOWNGRADE)

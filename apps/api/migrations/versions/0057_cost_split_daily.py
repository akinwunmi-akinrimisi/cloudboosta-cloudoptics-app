"""AWS split cost allocation lines per day (cost map stage 3, ADR-023 section 5 "Containers").

- ``cost_split_daily``: day x account x Region x parent resource x resource x service x usage
  type x tag set, for rows of the bill export with a non-empty
  ``split_line_item_parent_resource_id`` (only in exports that include split cost allocation
  data). ``kind`` is ``container`` (ECS tasks and EKS pods on an EC2 instance), ``networking``
  (NAT gateway, instance and peering traffic with a networking flexible cost allocation
  policy) or ``other`` (stored, not used yet). ``split_cost_usd`` is
  ``split_line_item_split_cost``; ``unused_cost_usd`` is ``split_line_item_unused_cost``
  (0 when absent).
- These rows never count in ``cost_daily`` or ``cost_resource_daily``: AWS keeps the shared
  resource's own line at its full cost, and adding the split lines "counts that cost twice"
  (example-split-cost-allocation-data-networking.html, read 16 Dec 2026).
- Owned by ingestion: replaced per connection and billing period in the transaction that
  replaces ``cost_resource_daily`` (as 0023). The connection is a composite reference
  ``(tenant_id, connection_id)`` (the pattern of 0053), so a row cannot point at another
  workspace's connection even for the table owner. ENABLE + FORCE RLS with the tenant policy.

Revision ID: 0057
Revises: 0056
"""

from cloudoptics.platform.migration_sql import run_sql

revision = "0057"
down_revision = "0056"
branch_labels = None
depends_on = None

APP_ROLE = "cloudoptics_app"

UPGRADE = f"""
CREATE TABLE cost_split_daily (
  tenant_id           uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  connection_id       uuid NOT NULL,
  usage_date          date NOT NULL,
  billing_period      date NOT NULL,
  provider_account_id char(12) NOT NULL,
  region_id           text,
  kind                text NOT NULL CHECK (kind IN ('container', 'networking', 'other')),
  parent_resource_id  text NOT NULL,
  resource_id         text NOT NULL,
  service_code        text NOT NULL,
  usage_type          text NOT NULL,
  tag_set_hash        bytea,
  split_cost_usd      numeric(18, 6) NOT NULL,
  unused_cost_usd     numeric(18, 6) NOT NULL DEFAULT 0,
  FOREIGN KEY (tenant_id, connection_id) REFERENCES cloud_connection (tenant_id, id)
    ON DELETE CASCADE
);
CREATE INDEX ON cost_split_daily (connection_id, billing_period);
CREATE INDEX ON cost_split_daily (tenant_id, usage_date);

ALTER TABLE cost_split_daily ENABLE ROW LEVEL SECURITY;
ALTER TABLE cost_split_daily FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON cost_split_daily
  USING (tenant_id = app_current_tenant())
  WITH CHECK (tenant_id = app_current_tenant());
GRANT SELECT, INSERT, DELETE ON cost_split_daily TO {APP_ROLE};
"""

DOWNGRADE = """
DROP TABLE IF EXISTS cost_split_daily;
"""


def upgrade() -> None:
    run_sql(UPGRADE)


def downgrade() -> None:
    run_sql(DOWNGRADE)

"""Application cost map, stage 4: Cloudoptics staff read the stage 5a exit gate.

- ``map_group`` gets ``analytics_read``: a SELECT-only policy that needs
  ``app.analytics_read = 'on'`` (``app_analytics_reader()``, migration 0038). Only the staff
  analytics dependency sets it, after the platform-admin and MFA checks, inside the request's
  transaction. ``GET /v1/admin/analytics/map-gate`` uses it to count decided suggestions across
  workspaces (counts only; no workspace is named). Writes stay tenant-scoped.

Revision ID: 0059
Revises: 0058
"""

from cloudoptics.platform.migration_sql import run_sql

revision = "0059"
down_revision = "0058"
branch_labels = None
depends_on = None

UPGRADE = """
CREATE POLICY analytics_read ON map_group FOR SELECT USING (app_analytics_reader());
"""

DOWNGRADE = """
DROP POLICY IF EXISTS analytics_read ON map_group;
"""


def upgrade() -> None:
    run_sql(UPGRADE)


def downgrade() -> None:
    run_sql(DOWNGRADE)

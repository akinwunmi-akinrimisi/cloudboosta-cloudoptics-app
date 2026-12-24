"""PRD v2 GRD (stage 3b, AWS only; ADR-026): the latest guardrail check per connection.

``guardrail_check`` holds one row per connection, replaced by each check (on connect and daily):
``status`` is ``ok``, ``missing`` or ``couldnt_check`` with its ``reason``; the count and flags
are those read (NULL when not read). ``caveats`` are notes on the answer: ``org_members`` (a
management account; budgets its member accounts set for themselves are not visible from it),
``forecast_alert`` (the alert the answer rests on is a forecast alert) and the ``partial_*``
notes (the budget the answer rests on watches only part of the spending: a filter, an AI cost
budget, a metric not known to be whole-account, spend counted per person, or another billing
view). ``budget_unhealthy`` is a "couldn't check": every alert or action found is on a budget AWS
marks unhealthy; AWS's reason is logged, not kept. ``budget_list_not_found``: the budget list
answered NotFoundException, which AWS does not document as "no budgets".
``action_type_unknown``: nothing counted, and a budget action of a type the check does not know
exists (the type is logged, not kept). No budget names, alert addresses, action details or
organization account IDs are kept.

``verdict`` and ``verdict_at`` are the last ``ok`` or ``missing`` from a complete read: a later
``couldnt_check`` leaves them as they were (a temporary failure keeps the last known answer, and
the Overview says when it was found), and the next complete read replaces them, so a warning
clears as soon as a guardrail appears (GRD AC5). ``status_since`` is when the status last
changed. The row goes with its connection (ON DELETE CASCADE) and with the workspace
(privacy/deletion.py).

Revision ID: 0078
Revises: 0080
"""

from cloudoptics.platform.migration_sql import run_sql

revision = "0078"
down_revision = "0080"
branch_labels = None
depends_on = None

APP_ROLE = "cloudoptics_app"

UPGRADE = f"""
CREATE TABLE guardrail_check (
  tenant_id        uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  connection_id    uuid NOT NULL,
  provider         text NOT NULL DEFAULT 'aws' CHECK (provider IN ('aws')),
  status           text NOT NULL CHECK (status IN ('ok', 'missing', 'couldnt_check')),
  reason           text NOT NULL CHECK (reason IN ('alert', 'action', 'no_budget', 'no_alert',
                     'access_denied', 'throttled', 'template_too_old', 'too_many_budgets',
                     'budgets_elsewhere', 'org_unreadable', 'budget_unhealthy',
                     'budget_list_not_found', 'action_type_unknown', 'not_connected',
                     'error')),
  budget_count     integer CHECK (budget_count >= 0),
  alerting         boolean,
  has_action       boolean,
  caveats          text[] NOT NULL DEFAULT '{{}}'
                     CHECK (caveats <@ ARRAY['org_members', 'forecast_alert', 'partial_filter',
                       'partial_ai', 'partial_metric', 'partial_people',
                       'partial_view']::text[]),
  template_version text CHECK (char_length(template_version) <= 32),
  checked_at       timestamptz NOT NULL DEFAULT now(),
  status_since     timestamptz NOT NULL DEFAULT now(),
  verdict          text CHECK (verdict IN ('ok', 'missing')),
  verdict_at       timestamptz,
  PRIMARY KEY (tenant_id, connection_id),
  FOREIGN KEY (tenant_id, connection_id) REFERENCES cloud_connection (tenant_id, id)
    ON DELETE CASCADE,
  CHECK ((status = 'ok') = (reason IN ('alert', 'action'))),
  CHECK ((status = 'missing') = (reason IN ('no_budget', 'no_alert'))),
  CHECK ((verdict IS NULL) = (verdict_at IS NULL)),
  CHECK (status = 'couldnt_check' OR verdict = status)
);

ALTER TABLE guardrail_check ENABLE ROW LEVEL SECURITY;
ALTER TABLE guardrail_check FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON guardrail_check
  USING (tenant_id = app_current_tenant())
  WITH CHECK (tenant_id = app_current_tenant());

GRANT SELECT, INSERT, UPDATE, DELETE ON guardrail_check TO {APP_ROLE};
"""

DOWNGRADE = """
DROP TABLE guardrail_check;
"""


def upgrade() -> None:
    run_sql(UPGRADE)


def downgrade() -> None:
    run_sql(DOWNGRADE)

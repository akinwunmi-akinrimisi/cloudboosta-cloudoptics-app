"""PRD v2 stage 3c: design partners and their answers to the six questions (ADR-034).

Staff only: no customer route reads or writes either table.

- ``design_partner``: the workspaces Cloudoptics staff put in the design-partner programme, who
  added each and when. ``added_by_email`` is a copy of the staff member's sign-in email at the
  time, as ``map_review.decided_by_email`` (0071): staff are not members of the workspace, so
  its scope cannot read their ``app_user`` row.
- ``design_partner_answer``: one answer per partner and question, keyed by the question's
  **number** (1 to 6, ``analytics.partner_questions``), never its wording, with who recorded it
  and when. Free text that may hold personal data: at most 2,000 characters (a CHECK, as the
  API's own limit), never logged and never copied into the audit log (the audit log outlives
  the workspace, ``privacy.deletion.KEPT``). Answers go with the workspace (``ON DELETE
  CASCADE`` from ``tenant``) and with the partner row when staff take the workspace out of the
  programme.

Row-level security, forced on both: ``tenant_isolation`` (staff read and write a partner's rows
in that workspace's own scope, as the deployment review routes do), plus ``analytics_read`` on
``design_partner`` only, so the staff list (``app.analytics_read = 'on'``, set by the staff
dependency after the platform-admin and MFA checks) finds which workspaces are partners. The
answers have no cross-workspace policy at all.

Revision ID: 0087
Revises: 0082
"""

from cloudoptics.platform.migration_sql import run_sql

revision = "0087"
down_revision = "0082"
branch_labels = None
depends_on = None

APP_ROLE = "cloudoptics_app"

UPGRADE = f"""
CREATE TABLE design_partner (
  tenant_id      uuid PRIMARY KEY REFERENCES tenant(id) ON DELETE CASCADE,
  added_by_email text CHECK (char_length(added_by_email) <= 320),
  added_at       timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE design_partner_answer (
  tenant_id         uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  question          smallint NOT NULL CHECK (question BETWEEN 1 AND 6),
  answer            text NOT NULL CHECK (char_length(answer) BETWEEN 1 AND 2000),
  recorded_by_email text CHECK (char_length(recorded_by_email) <= 320),
  recorded_at       timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, question),
  FOREIGN KEY (tenant_id) REFERENCES design_partner (tenant_id) ON DELETE CASCADE
);

ALTER TABLE design_partner ENABLE ROW LEVEL SECURITY;
ALTER TABLE design_partner FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON design_partner
  USING (tenant_id = app_current_tenant())
  WITH CHECK (tenant_id = app_current_tenant());
CREATE POLICY analytics_read ON design_partner FOR SELECT USING (app_analytics_reader());

ALTER TABLE design_partner_answer ENABLE ROW LEVEL SECURITY;
ALTER TABLE design_partner_answer FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON design_partner_answer
  USING (tenant_id = app_current_tenant())
  WITH CHECK (tenant_id = app_current_tenant());

GRANT SELECT, INSERT, DELETE ON design_partner TO {APP_ROLE};
GRANT SELECT, INSERT, UPDATE, DELETE ON design_partner_answer TO {APP_ROLE};
"""

DOWNGRADE = """
DROP TABLE IF EXISTS design_partner_answer;
DROP TABLE IF EXISTS design_partner;
"""


def upgrade() -> None:
    run_sql(UPGRADE)


def downgrade() -> None:
    run_sql(DOWNGRADE)

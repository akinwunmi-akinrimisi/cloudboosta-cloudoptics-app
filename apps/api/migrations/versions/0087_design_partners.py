"""PRD v2 stage 3c: design partners and their answers to the six questions (ADR-034).

Staff only: no customer route reads or writes either table.

- ``design_partner``: the workspaces Cloudoptics staff put in the design-partner programme, who
  added each and when. ``added_by`` is the staff member's user id, never a copy of their email
  (shown from ``app_user`` at read time: the workspace's scope can read the account of anyone
  who wrote in its audit log, 0041, and adding a partner writes there); ``ON DELETE SET NULL``,
  so a staff member's account can go and the row stays, shown as former staff.
- ``design_partner_answer``: one answer per partner and question, keyed by the question's
  **number** (1 to 6, ``analytics.partner_questions``), never its wording, with who recorded it
  (``recorded_by``, a user id as ``added_by``) and when. Free text that may hold personal data:
  at most 2,000 characters (a CHECK, as the API's own limit), never logged and never copied
  into the audit log (the audit log outlives the workspace, ``privacy.deletion.KEPT``). Answers
  go with the workspace (``ON DELETE CASCADE`` from ``tenant``) and with the partner row when
  staff take the workspace out of the programme.

Row-level security, forced on both. ``design_partner``: reads in the workspace's own scope
(``tenant_isolation``, SELECT only), plus ``analytics_read`` so the staff list
(``app.analytics_read = 'on'``, set by the partner routes after the platform-admin and MFA
checks) finds which workspaces are partners. Adding and removing a partner (``staff_add``,
``staff_remove``) need the workspace's scope **and** the staff analytics scope, as the answers
do: with the workspace's scope alone a partner row could be deleted, and its cascade would take
answers that scope cannot read (review of #226). ``design_partner_answer``: one policy,
``staff_notes``, narrower than tenant isolation: the workspace's scope **and** the staff
analytics scope, for reads and writes. The workspace's own members' requests never turn the
analytics scope on, so even a bug in a customer route cannot read or remove staff's notes;
there is no cross-workspace read. The deletion job turns it on for its counts
(``privacy.deletion.delete_tenant_data``); the workspace itself goes by cascade from
``tenant``.

Revision ID: 0087
Revises: 0083
"""

from cloudoptics.platform.migration_sql import run_sql

revision = "0087"
down_revision = "0083"
branch_labels = None
depends_on = None

APP_ROLE = "cloudoptics_app"

UPGRADE = f"""
CREATE TABLE design_partner (
  tenant_id uuid PRIMARY KEY REFERENCES tenant(id) ON DELETE CASCADE,
  added_by  uuid REFERENCES app_user(id) ON DELETE SET NULL,
  added_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX design_partner_added_by_idx ON design_partner (added_by) WHERE added_by IS NOT NULL;

CREATE TABLE design_partner_answer (
  tenant_id   uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  question    smallint NOT NULL CHECK (question BETWEEN 1 AND 6),
  answer      text NOT NULL CHECK (char_length(answer) BETWEEN 1 AND 2000),
  recorded_by uuid REFERENCES app_user(id) ON DELETE SET NULL,
  recorded_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, question),
  FOREIGN KEY (tenant_id) REFERENCES design_partner (tenant_id) ON DELETE CASCADE
);
CREATE INDEX design_partner_answer_recorded_by_idx ON design_partner_answer (recorded_by)
  WHERE recorded_by IS NOT NULL;

ALTER TABLE design_partner ENABLE ROW LEVEL SECURITY;
ALTER TABLE design_partner FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON design_partner FOR SELECT
  USING (tenant_id = app_current_tenant());
CREATE POLICY analytics_read ON design_partner FOR SELECT USING (app_analytics_reader());
CREATE POLICY staff_add ON design_partner FOR INSERT
  WITH CHECK (tenant_id = app_current_tenant() AND app_analytics_reader());
CREATE POLICY staff_remove ON design_partner FOR DELETE
  USING (tenant_id = app_current_tenant() AND app_analytics_reader());

ALTER TABLE design_partner_answer ENABLE ROW LEVEL SECURITY;
ALTER TABLE design_partner_answer FORCE ROW LEVEL SECURITY;
CREATE POLICY staff_notes ON design_partner_answer
  USING (tenant_id = app_current_tenant() AND app_analytics_reader())
  WITH CHECK (tenant_id = app_current_tenant() AND app_analytics_reader());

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

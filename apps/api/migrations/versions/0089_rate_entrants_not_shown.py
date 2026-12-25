"""The rate history's entrants are no longer visible to every session.

0041 let every session read the ``app_user`` row (email and name) of each staff member who had
entered an exchange rate, so that the rate history (``GET /v1/fx/rates``) could name them. The
history now names no one: a manual rate shows "Cloudoptics staff" and a feed rate no entrant
(``fx.service.history``). Who entered a rate stays in the platform audit log (``fx_rate.set``,
with the staff member as actor), which only staff read. This migration gives
``app_user_visible`` 0041's expression without the ``fx_rate`` clause, so a session sees:

- itself (``app.user_id``);
- everyone, in the staff console (``app.support_console``, set only after the platform-admin
  and MFA checks; 0035);
- the members of the workspace in context (``app.tenant_id``);
- people who acted in that workspace (its audit-log actors) or hold a break-glass grant for it.

``ALTER POLICY ... USING`` replaces the expression in place: "the role list, using_expression,
and check_expression are replaced independently if specified" and the command (SELECT) cannot
change (PostgreSQL 16, ALTER POLICY). It runs in the migration's transaction, so no session sees
``app_user`` with the policy half changed. Changing a policy reads and writes no row, so the
NO FORCE / FORCE wrap that a data change under FORCE ROW LEVEL SECURITY needs (0024, 0072) has
nothing to do here; ``app_user`` is ENABLE, not FORCE, ROW LEVEL SECURITY anyway (0041), and
the table owner runs ALTER POLICY.

``fx_rate_entered_by_idx`` (0041) stays: it is small, and the downgrade's clause uses it again.

Revision ID: 0089
Revises: 0076 (main's head after #197: 0082 -> 0076)
"""

from cloudoptics.platform.migration_sql import run_sql

revision = "0089"
down_revision = "0076"
branch_labels = None
depends_on = None

# 0041's clauses, in 0041's order, less the rate entrants.
KEPT = """
  id = app_current_user()
  OR app_support_console()
  OR EXISTS (SELECT 1 FROM membership m
             WHERE m.user_id = app_user.id AND m.tenant_id = app_current_tenant())
  OR EXISTS (SELECT 1 FROM audit_log a
             WHERE a.actor_id = app_user.id AND a.tenant_id = app_current_tenant())
  OR EXISTS (SELECT 1 FROM support_access_grant g
             WHERE g.staff_user_id = app_user.id AND g.tenant_id = app_current_tenant())
"""

UPGRADE = f"""
ALTER POLICY app_user_visible ON app_user USING ({KEPT});
"""

# Back to 0041's policy: the rate entrants are visible to every session again.
DOWNGRADE = f"""
ALTER POLICY app_user_visible ON app_user USING ({KEPT}
  OR EXISTS (SELECT 1 FROM fx_rate r WHERE r.entered_by = app_user.id)
);
"""


def upgrade() -> None:
    run_sql(UPGRADE)


def downgrade() -> None:
    run_sql(DOWNGRADE)

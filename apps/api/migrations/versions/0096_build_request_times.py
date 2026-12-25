"""Cost map S5b: when a build request was contacted and closed, and by whom.

``map_build_request`` gains three nullable columns, which the staff route
``PATCH /v1/admin/costmap/build-requests/{id}`` sets in the same UPDATE that changes the
status (``review_routes.update_build_request``), at that statement's time
(``statement_timestamp()``, not the transaction's start: a change that waited for the row lock
records when it was made):

- ``contacted_at``: when staff marked the request contacted. NULL until then, and stays NULL on a
  request closed straight from open.
- ``closed_at`` and ``closed_by_email``: when staff closed it, and the closing staff member's
  sign-in email, as ``map_review.decided_by_email`` records who decided a review (0071).

The customer's build request answers (``deploy_routes.BuildRequestOut``) carry none of the three.
The workspace's audit log does show each status change with its time and the staff member's name
and email (the audit row's actor, which 0041's ``app_user_visible`` lets the workspace read, as
for every staff action); that row's payload is the status and the item, not these columns.

A closed request stays closed (``BUILD_MOVES``), so neither time is ever overwritten.

No backfill: nothing recorded these before, so requests contacted or closed before this
migration keep NULL times and no email (NULL means not recorded). A request contacted before
this migration and closed after it shows a close time and no contact time.

The checks hold one way only: a time only with its status (``contacted_at`` on a contacted or
closed request, ``closed_at`` on a closed one), who closed it only with when, and a close no
earlier than the contact (when both are known). The other direction (closed means ``closed_at``
is set) would fail on the requests closed before this migration, which have no time, so it is
not checked; the route sets both on every close from now on. Every existing row has NULL in all
three, so adding the checks scans the (small) table and passes.

No grant: the app role's table-level UPDATE on ``map_build_request`` from 0071 covers the new
columns (PostgreSQL 16, GRANT: a privilege holds "on a column if they hold that privilege for
either the specific column or its whole table"). Unlike 0074 and 0077, where the role holds
column grants only, a column grant here would limit nothing.

ADD COLUMN and ADD CONSTRAINT are DDL, not row access, so the table's FORCE ROW LEVEL SECURITY
plays no part (no NO FORCE wrap; nothing here reads or writes a row). A nullable column without
a default needs no table rewrite (ALTER TABLE, Notes).

Revision ID: 0096
Revises: 0081
"""

from cloudoptics.platform.migration_sql import run_sql

revision = "0096"
down_revision = "0081"
branch_labels = None
depends_on = None

UPGRADE = """
ALTER TABLE map_build_request
  ADD COLUMN contacted_at timestamptz,
  ADD COLUMN closed_at timestamptz,
  ADD COLUMN closed_by_email text CHECK (char_length(closed_by_email) <= 320),
  ADD CONSTRAINT map_build_request_contacted_at_status
    CHECK (contacted_at IS NULL OR status IN ('contacted', 'closed')),
  ADD CONSTRAINT map_build_request_closed_at_status
    CHECK (closed_at IS NULL OR status = 'closed'),
  ADD CONSTRAINT map_build_request_closed_by_with_time
    CHECK (closed_by_email IS NULL OR closed_at IS NOT NULL),
  ADD CONSTRAINT map_build_request_closed_after_contacted
    CHECK (closed_at IS NULL OR contacted_at IS NULL OR closed_at >= contacted_at);
"""

# Dropping a column drops the checks that use it.
DOWNGRADE = """
ALTER TABLE map_build_request
  DROP COLUMN IF EXISTS closed_by_email,
  DROP COLUMN IF EXISTS closed_at,
  DROP COLUMN IF EXISTS contacted_at;
"""


def upgrade() -> None:
    run_sql(UPGRADE)


def downgrade() -> None:
    run_sql(DOWNGRADE)

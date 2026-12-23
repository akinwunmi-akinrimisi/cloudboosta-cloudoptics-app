"""Cost map S5b PR 9 (plan Task 25): reviews, build requests and the narrative settings.

- ``map_review``: one review of a recommended option (ADR-024 S47 as amended: approvals are
  keyed on ``decision_key``, not ``facts_hash``; review I4). ``approved_saving_p50`` and
  ``approved_saving_p10`` hold the saving under review (pending) or as approved, so a later
  report can tell whether it moved beyond the re-gate threshold (``plan.needs_regate``). The
  plan's UNIQUE over (group, workload, option, variant, decision_key) is a **partial** unique
  index over the live rows (pending and approved): a saving that moves beyond the threshold
  under the same key supersedes the row and opens a new pending one with the same key.
  A review outlives its report (#185 review fix round 1, 6): retention sets ``report_id`` to
  NULL (ON DELETE SET NULL) and the decision (``decided_by_email``, ``decided_at``, ``note``)
  stays. The report job's trim keeps a report while it has a live review
  (``deploy_jobs.TRIM_REPORTS``), and closes a live review whose option left the plan
  (``superseded_reason = withdrawn``; ``changed`` when its key or saving moved).
- ``map_build_request``: a customer's "help me build this" request for one plan item (an
  option or a move; Task 27 writes them). It outlives report retention (``report_id`` is set to
  NULL), and the report job sets ``changed_at`` when the item is withdrawn or its decision key
  changes. ``item_id`` is the option id (``<option>/<variant>`` when it has a variant) or the
  move id.
- ``map_report.pack``: the customer evidence pack the report's wording was written from
  (``report/pack.py``; review I5: approved items' numbers only).
- ``tenant.narrative_enabled`` and ``tenant.narrative_real_names`` (X2): the workspace admin's
  switches for Claude's wording and for sending real resource names to it (off: labels only).
- ``app_deploy_reviewer()``: true when ``app.deploy_review = 'on'``, which only the staff review
  routes set after the platform-admin and MFA checks (Task 27; the 0038 pattern).
  ``deploy_review_read`` lets those routes read the review inputs across workspaces;
  ``deploy_review_write`` lets them update reviews and build requests only.

Revision ID: 0071
Revises: 0070
"""

from cloudoptics.platform.migration_sql import run_sql

revision = "0071"
down_revision = "0070"
branch_labels = None
depends_on = None

APP_ROLE = "cloudoptics_app"

READ_TABLES = (
    "map_review",
    "map_build_request",
    "map_report",
    "map_option_eval",
    "map_move_eval",
    "map_workload",
    "map_profile",
    "map_group",
)
WRITE_TABLES = ("map_review", "map_build_request")

_READ = "\n".join(
    f"CREATE POLICY deploy_review_read ON {t} FOR SELECT USING (app_deploy_reviewer());"
    for t in READ_TABLES
)
_WRITE = "\n".join(
    f"CREATE POLICY deploy_review_write ON {t} FOR UPDATE USING (app_deploy_reviewer()) "
    "WITH CHECK (app_deploy_reviewer());"
    for t in WRITE_TABLES
)

UPGRADE = f"""
CREATE FUNCTION app_deploy_reviewer() RETURNS boolean LANGUAGE sql STABLE AS
  $$ SELECT coalesce(current_setting('app.deploy_review', true), '') = 'on' $$;
GRANT EXECUTE ON FUNCTION app_deploy_reviewer() TO {APP_ROLE};

CREATE TABLE map_review (
  id                  uuid NOT NULL,
  tenant_id           uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  group_id            uuid NOT NULL,
  report_id           uuid,
  workload_id         text NOT NULL CHECK (workload_id ~ '^w-[0-9a-f]{{16}}$'),
  option_id           text NOT NULL CHECK (char_length(option_id) <= 64),
  variant             text NOT NULL DEFAULT '' CHECK (char_length(variant) <= 64),
  decision_key        bytea NOT NULL CHECK (octet_length(decision_key) = 32),
  facts_hash          bytea,
  approved_saving_p50 numeric(18, 6),
  approved_saving_p10 numeric(18, 6),
  status              text NOT NULL DEFAULT 'pending'
                        CHECK (status IN ('pending', 'approved', 'rejected', 'superseded')),
  superseded_reason   text CHECK (superseded_reason IN ('changed', 'withdrawn')),
  decided_by_email    text CHECK (char_length(decided_by_email) <= 320),
  decided_at          timestamptz,
  note                text CHECK (char_length(note) <= 2000),
  created_at          timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, id),
  FOREIGN KEY (tenant_id, group_id) REFERENCES map_group (tenant_id, id) ON DELETE CASCADE,
  FOREIGN KEY (tenant_id, report_id) REFERENCES map_report (tenant_id, id)
    ON DELETE SET NULL (report_id),
  CHECK ((status = 'superseded') = (superseded_reason IS NOT NULL))
);
CREATE UNIQUE INDEX map_review_live_key ON map_review
  (tenant_id, group_id, workload_id, option_id, variant, decision_key)
  WHERE status IN ('pending', 'approved');
CREATE INDEX ON map_review (tenant_id, report_id);
CREATE INDEX ON map_review (tenant_id, group_id, status);

CREATE TABLE map_build_request (
  id           uuid NOT NULL,
  tenant_id    uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  group_id     uuid NOT NULL,
  report_id    uuid,
  workload_id  text NOT NULL CHECK (workload_id ~ '^w-[0-9a-f]{{16}}$'),
  item_id      text NOT NULL CHECK (char_length(item_id) <= 130),
  kind         text NOT NULL CHECK (kind IN ('option', 'move')),
  decision_key bytea CHECK (decision_key IS NULL OR octet_length(decision_key) = 32),
  requested_by uuid REFERENCES app_user(id) ON DELETE SET NULL,
  requested_at timestamptz NOT NULL DEFAULT now(),
  status       text NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'contacted', 'closed')),
  changed_at   timestamptz,
  PRIMARY KEY (tenant_id, id),
  FOREIGN KEY (tenant_id, group_id) REFERENCES map_group (tenant_id, id) ON DELETE CASCADE,
  FOREIGN KEY (tenant_id, report_id) REFERENCES map_report (tenant_id, id)
    ON DELETE SET NULL (report_id)
);
CREATE INDEX ON map_build_request (tenant_id, group_id, status);
CREATE INDEX ON map_build_request (tenant_id, report_id);

ALTER TABLE map_review ENABLE ROW LEVEL SECURITY;
ALTER TABLE map_review FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON map_review
  USING (tenant_id = app_current_tenant())
  WITH CHECK (tenant_id = app_current_tenant());

ALTER TABLE map_build_request ENABLE ROW LEVEL SECURITY;
ALTER TABLE map_build_request FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON map_build_request
  USING (tenant_id = app_current_tenant())
  WITH CHECK (tenant_id = app_current_tenant());

{_READ}
{_WRITE}

GRANT SELECT, INSERT, UPDATE, DELETE ON map_review, map_build_request TO {APP_ROLE};

ALTER TABLE map_report ADD COLUMN pack jsonb CHECK (pack IS NULL OR jsonb_typeof(pack) = 'object');

ALTER TABLE tenant
  ADD COLUMN narrative_enabled boolean NOT NULL DEFAULT true,
  ADD COLUMN narrative_real_names boolean NOT NULL DEFAULT false;
"""

_DROP = "\n".join(
    f"DROP POLICY IF EXISTS deploy_review_read ON {t};"
    for t in READ_TABLES
    if t not in WRITE_TABLES
)

DOWNGRADE = f"""
ALTER TABLE tenant DROP COLUMN IF EXISTS narrative_real_names;
ALTER TABLE tenant DROP COLUMN IF EXISTS narrative_enabled;
ALTER TABLE map_report DROP COLUMN IF EXISTS pack;
{_DROP}
DROP TABLE IF EXISTS map_build_request;
DROP TABLE IF EXISTS map_review;
DROP FUNCTION IF EXISTS app_deploy_reviewer();
"""


def upgrade() -> None:
    run_sql(UPGRADE)


def downgrade() -> None:
    run_sql(DOWNGRADE)

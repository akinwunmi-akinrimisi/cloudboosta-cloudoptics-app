"""Cost map S5b.4: report tables and the judges' run table (ADR-023 §8, ADR-024 §9 and A4; plan
Task 15).

- ``map_report``: one row per report of an application (ADR-023 §8) plus ADR-024 A4's versions
  (``options_version``, ``vetoes_version``, ``moves_version``, ``profile_ids``), the gate
  (``gate``), ``status`` (running, ready, failed) and ``wording_note``. ``narrative_source`` is
  jsonb (one value per section, X2) where ADR-023 had one text value. The report job keeps the
  last 6 per application; the build-request and review exceptions arrive with their tables
  (PR 9). The snapshot a report points to is kept by the map's snapshot retention.
  ``missing_prices`` lists the Price List refs the report could not price from the cache (the
  report makes no AWS call; #172 review I3). ``scheduler_read`` lets the daily
  ``pricing.missing_refs`` job read them across workspaces (the 0003 pattern).
- ``map_option_eval``: ADR-024 §9 plus ``review_needed`` and ``reason_key``. ``variant`` is ''
  for an option without variants (it is part of the key). Stored savings are ordered (S44).
- ``map_move_eval``: one row per move per workload of a report (tune and re-platform moves).
- ``map_judge_run``: exactly ADR-024 §9 (moved here from PR 12, review I10; PR 9b and PR 12b-2
  read it). ``analytics_read`` lets the staff analytics dependency count runs across workspaces
  (the 0059 pattern). Nothing writes it until Tasks 38 and 39; its 400-day retention arrives with
  its writer.
- ``aws_price_miss``: a Price List ref the daily ``pricing.missing_refs`` job looked for and
  could not cache ("looked, none"; #172 review round 2 I-2): AWS listed no product
  (``no_product``) or the fetch was refused for a partial new version (``partial_version``),
  with the date. The job asks again at most weekly; a report reads "AWS lists no price for this"
  for it. Public Price List data like 0064's tables: no ``tenant_id``, no row-level security
  (``tests/test_rls_lint.py`` ``SHARED_TABLES``); the app role may SELECT, INSERT and UPDATE
  ``reason`` and ``looked_at``.

Every reference to a parent is composite ``(tenant_id, ...)``. RLS is ENABLE + FORCE with the
tenant policy on all four tables; the app role is not the owner.

Revision ID: 0066
Revises: 0065
"""

from cloudoptics.platform.migration_sql import run_sql

revision = "0066"
down_revision = "0065"
branch_labels = None
depends_on = None

APP_ROLE = "cloudoptics_app"

UPGRADE = f"""
CREATE TABLE map_report (
  id                uuid NOT NULL,
  tenant_id         uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  group_id          uuid NOT NULL,
  snapshot_id       uuid NOT NULL,
  catalogue_version text CHECK (char_length(catalogue_version) <= 64),
  options_version   text CHECK (char_length(options_version) <= 64),
  vetoes_version    text CHECK (char_length(vetoes_version) <= 64),
  moves_version     text CHECK (char_length(moves_version) <= 64),
  price_list        jsonb NOT NULL DEFAULT '{{}}' CHECK (jsonb_typeof(price_list) = 'object'),
  metrics_window    tstzrange,
  answers           jsonb NOT NULL DEFAULT '{{}}' CHECK (jsonb_typeof(answers) = 'object'),
  profile_ids       uuid[] NOT NULL DEFAULT '{{}}',
  facts_hash        bytea,
  gate              jsonb CHECK (gate IS NULL OR jsonb_typeof(gate) = 'object'),
  plan              jsonb NOT NULL DEFAULT '{{}}' CHECK (jsonb_typeof(plan) = 'object'),
  narrative         jsonb,
  narrative_source  jsonb,
  model_id          text CHECK (char_length(model_id) <= 128),
  status            text NOT NULL CHECK (status IN ('running', 'ready', 'failed')),
  wording_note      text CHECK (char_length(wording_note) <= 500),
  missing_prices    jsonb NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(missing_prices) = 'array'),
  created_at        timestamptz NOT NULL DEFAULT now(),
  created_by        uuid REFERENCES app_user(id) ON DELETE SET NULL,
  PRIMARY KEY (tenant_id, id),
  FOREIGN KEY (tenant_id, group_id) REFERENCES map_group (tenant_id, id) ON DELETE CASCADE,
  FOREIGN KEY (tenant_id, snapshot_id) REFERENCES map_snapshot (tenant_id, id) ON DELETE CASCADE
);
CREATE INDEX ON map_report (tenant_id, group_id, created_at DESC);
CREATE INDEX ON map_report (tenant_id, snapshot_id);

CREATE TABLE map_option_eval (
  tenant_id           uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  report_id           uuid NOT NULL,
  workload_id         text NOT NULL CHECK (workload_id ~ '^w-[0-9a-f]{{16}}$'),
  option_id           text NOT NULL CHECK (char_length(option_id) <= 64),
  variant             text NOT NULL DEFAULT '' CHECK (char_length(variant) <= 64),
  status              text NOT NULL CHECK (status IN ('recommended', 'listed', 'blocked',
                        'couldnt_price', 'couldnt_check')),
  list_month_usd      numeric(18, 6),
  effective_month_usd numeric(18, 6),
  saving_p10          numeric(18, 6),
  saving_p50          numeric(18, 6),
  saving_p90          numeric(18, 6),
  one_off             jsonb,
  payback             jsonb,
  break_even          jsonb,
  vetoes              jsonb,
  confidence          text CHECK (confidence IN ('high', 'medium', 'low')),
  review_needed       boolean NOT NULL DEFAULT false,
  reason_key          text CHECK (char_length(reason_key) <= 64),
  PRIMARY KEY (tenant_id, report_id, workload_id, option_id, variant),
  CHECK (saving_p10 <= saving_p50 AND saving_p50 <= saving_p90),
  FOREIGN KEY (tenant_id, report_id) REFERENCES map_report (tenant_id, id) ON DELETE CASCADE
);

CREATE TABLE map_move_eval (
  tenant_id    uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  report_id    uuid NOT NULL,
  workload_id  text NOT NULL CHECK (workload_id ~ '^w-[0-9a-f]{{16}}$'),
  move_id      text NOT NULL CHECK (char_length(move_id) <= 16),
  status       text NOT NULL CHECK (status IN ('recommended', 'listed', 'blocked',
                 'couldnt_check', 'couldnt_price')),
  saving_p10   numeric(18, 6),
  saving_p50   numeric(18, 6),
  saving_p90   numeric(18, 6),
  one_off      jsonb,
  payback      jsonb,
  confidence   text CHECK (confidence IN ('high', 'medium', 'low')),
  reason_key   text CHECK (char_length(reason_key) <= 64),
  evidence     jsonb,
  config_after jsonb,
  PRIMARY KEY (tenant_id, report_id, workload_id, move_id),
  CHECK (saving_p10 <= saving_p50 AND saving_p50 <= saving_p90),
  FOREIGN KEY (tenant_id, report_id) REFERENCES map_report (tenant_id, id) ON DELETE CASCADE
);

CREATE TABLE map_judge_run (
  id              uuid NOT NULL,
  tenant_id       uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  connection_id   uuid NOT NULL,
  kind            text NOT NULL CHECK (kind IN ('present', 'roundtrip', 'backtest',
                    'compute_optimizer')),
  run_at          timestamptz NOT NULL,
  options_version text,
  results         jsonb,
  PRIMARY KEY (tenant_id, id),
  FOREIGN KEY (tenant_id, connection_id) REFERENCES cloud_connection (tenant_id, id)
    ON DELETE CASCADE
);
CREATE INDEX ON map_judge_run (tenant_id, connection_id, kind, run_at DESC);

ALTER TABLE map_report ENABLE ROW LEVEL SECURITY;
ALTER TABLE map_report FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON map_report
  USING (tenant_id = app_current_tenant())
  WITH CHECK (tenant_id = app_current_tenant());
CREATE POLICY scheduler_read ON map_report FOR SELECT USING (app_scheduler());

ALTER TABLE map_option_eval ENABLE ROW LEVEL SECURITY;
ALTER TABLE map_option_eval FORCE ROW LEVEL SECURITY;

CREATE POLICY tenant_isolation ON map_option_eval
  USING (tenant_id = app_current_tenant())
  WITH CHECK (tenant_id = app_current_tenant());

ALTER TABLE map_move_eval ENABLE ROW LEVEL SECURITY;
ALTER TABLE map_move_eval FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON map_move_eval
  USING (tenant_id = app_current_tenant())
  WITH CHECK (tenant_id = app_current_tenant());

ALTER TABLE map_judge_run ENABLE ROW LEVEL SECURITY;
ALTER TABLE map_judge_run FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON map_judge_run
  USING (tenant_id = app_current_tenant())
  WITH CHECK (tenant_id = app_current_tenant());
CREATE POLICY analytics_read ON map_judge_run FOR SELECT USING (app_analytics_reader());

GRANT SELECT, INSERT, UPDATE, DELETE ON map_report TO {APP_ROLE};
GRANT SELECT, INSERT, DELETE ON map_option_eval, map_move_eval, map_judge_run TO {APP_ROLE};

CREATE TABLE aws_price_miss (
  service     text NOT NULL,
  region      text NOT NULL,
  filters_key text NOT NULL,
  reason      text NOT NULL CHECK (reason IN ('no_product', 'partial_version')),
  looked_at   timestamptz NOT NULL,
  PRIMARY KEY (service, region, filters_key)
);
GRANT SELECT, INSERT ON aws_price_miss TO {APP_ROLE};
GRANT UPDATE (reason, looked_at) ON aws_price_miss TO {APP_ROLE};
"""

DOWNGRADE = """
DROP TABLE IF EXISTS aws_price_miss;
DROP TABLE IF EXISTS map_judge_run;
DROP TABLE IF EXISTS map_move_eval;
DROP TABLE IF EXISTS map_option_eval;
DROP TABLE IF EXISTS map_report;
"""


def upgrade() -> None:
    run_sql(UPGRADE)


def downgrade() -> None:
    run_sql(DOWNGRADE)

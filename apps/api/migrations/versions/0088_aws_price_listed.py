"""PRD v2 stage 6a (LOC; ADR-035 §4, review #227 item 2): ``aws_price_listed``, the refs the
shared Price List cache fetched in full, and under which Price List version; and
``aws_price_attempt``, when the region planner last asked for each ref and how it went.

The cache (``aws_price_rate``, 0064) is shared by every caller, and callers fetch different refs:
S5b's EC2 hours are fetched for Linux only (``costmap/options/ec2_on_demand.yaml``), the region
planner's by usage type alone (every operating system and licence). The rows of one usage type
in one Region are then all its products only if its own ref was fetched under the version the
rate card reads. ``price_source.refresh_prices`` records each ref whose fetch returned products,
with the version it wrote them under; the planner reads a usage type's rows as complete only
when its ref's row names the card's current version (``location.planner.Cache``), and otherwise
asks for the ref ("price not fetched yet"), never pricing one product as another.

``aws_price_attempt`` (review #227 round 2 S1): the last time the region planner's job asked the
Price List for a ref, and how it went (``ok``, ``no_product``, or the failure: an AWS error
code such as ``ThrottlingException``, ``partial_version``, ``mixed_versions``, ``PageCapError``,
or the type of an error outside the fetch, such as a deadlock). Neither the page nor the job asks
for a ref again within ``price_source.ATTEMPT_COOLDOWN`` of its last attempt, so a reader can
never keep the account's Price List budget (shared with S5b) busy.

Public Price List data like 0064's and 0066's ``aws_price_miss``: no ``tenant_id``, no row-level
security (``tests/test_rls_lint.py`` ``SHARED_TABLES``). The app role may SELECT and INSERT
both, and UPDATE ``version`` and ``fetched_at`` of ``aws_price_listed`` and ``attempted_at``
and ``outcome`` of ``aws_price_attempt``; only ``costmap/price_source.py`` writes them
(``test_only_worker_modules_write_price_tables``).

Revision ID: 0088
Revises: 0083
"""

from cloudoptics.platform.migration_sql import run_sql

revision = "0088"
down_revision = "0083"
branch_labels = None
depends_on = None

APP_ROLE = "cloudoptics_app"

UPGRADE = f"""
CREATE TABLE aws_price_listed (
  service     text NOT NULL,
  region      text NOT NULL,
  filters_key text NOT NULL,
  version     text NOT NULL,
  fetched_at  timestamptz NOT NULL,
  PRIMARY KEY (service, region, filters_key)
);
GRANT SELECT, INSERT ON aws_price_listed TO {APP_ROLE};
GRANT UPDATE (version, fetched_at) ON aws_price_listed TO {APP_ROLE};

CREATE TABLE aws_price_attempt (
  service      text NOT NULL,
  region       text NOT NULL,
  filters_key  text NOT NULL,
  attempted_at timestamptz NOT NULL,
  outcome      text NOT NULL CHECK (outcome ~ '^[A-Za-z0-9_.]{{1,64}}$'),
  PRIMARY KEY (service, region, filters_key)
);
GRANT SELECT, INSERT ON aws_price_attempt TO {APP_ROLE};
GRANT UPDATE (attempted_at, outcome) ON aws_price_attempt TO {APP_ROLE};
"""

DOWNGRADE = """
DROP TABLE IF EXISTS aws_price_attempt;
DROP TABLE IF EXISTS aws_price_listed;
"""


def upgrade() -> None:
    run_sql(UPGRADE)


def downgrade() -> None:
    run_sql(DOWNGRADE)

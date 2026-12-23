"""Cost map S5b: public AWS prices cached from our own account (ADR-024 §3.2, Task 11, X3, X12).

Four global tables. They hold public AWS Price List and Spot price data only, the same for every
workspace, so they have no ``tenant_id`` and no row-level security; ``tests/test_rls_lint.py``
lists them in ``SHARED_TABLES`` with the reason "public AWS Price List data, no workspace data".

- ``aws_price_rate``: one row per on-demand price dimension of a Price List SKU, per Price List
  ``version``, with ``publication_date`` and ``effective_date``. ``attrs`` holds the product
  attributes the rate card matches on (and a tier's ``begin_range``/``end_range``).
  ``fetched_at`` is the last refresh that saw the row, so staleness (35 days) means "we have not
  confirmed this rate lately", not "AWS has not changed it".
- ``aws_spot_price``: EC2 Spot price changes from ``DescribeSpotPriceHistory``, keyed by
  Availability Zone **ID** (names differ between accounts).
- ``aws_spot_fetch``: per Region, the last successful ``DescribeSpotPriceHistory`` fetch. The
  rate card calls Spot prices stale 35 days after it, the same rule as Price List rates (review
  #168 I2): a Spot point can stay the latest one for months, so its own date says nothing.
- ``catalogue_price_check``: the weekly ``catalogue.verify_prices`` result per option and Region.

Grants: the API and the worker share one database role, so the app role may SELECT and INSERT,
and UPDATE ``fetched_at`` only (on ``aws_price_rate`` and ``aws_spot_fetch``). That only the
worker writes is enforced in code
(``tests/test_price_source.py::test_only_worker_modules_write_price_tables``), not by the
database: the accepted risk recorded for Task 40 (plan Task 11). No DELETE is granted.

Revision ID: 0064
Revises: 0063
"""

from cloudoptics.platform.migration_sql import run_sql

revision = "0064"
down_revision = "0063"
branch_labels = None
depends_on = None

APP_ROLE = "cloudoptics_app"

UPGRADE = f"""
CREATE TABLE aws_price_rate (
  service          text NOT NULL,
  region           text NOT NULL,
  sku              text NOT NULL,
  term             text NOT NULL,
  unit             text NOT NULL,
  usd              numeric(20, 10) NOT NULL CHECK (usd >= 0),
  attrs            jsonb NOT NULL DEFAULT '{{}}'::jsonb,
  version          text NOT NULL,
  publication_date timestamptz NOT NULL,
  effective_date   timestamptz NOT NULL,
  fetched_at       timestamptz NOT NULL,
  PRIMARY KEY (service, region, sku, term, version)
);
CREATE INDEX aws_price_rate_current_idx ON aws_price_rate (region, service, fetched_at DESC);

CREATE TABLE aws_spot_price (
  region              text NOT NULL,
  az_id               text NOT NULL,
  instance_type       text NOT NULL,
  product_description text NOT NULL,
  at                  timestamptz NOT NULL,
  usd                 numeric(20, 10) NOT NULL CHECK (usd >= 0),
  PRIMARY KEY (region, az_id, instance_type, product_description, at)
);
CREATE INDEX aws_spot_price_recent_idx ON aws_spot_price (region, at DESC);

CREATE TABLE aws_spot_fetch (
  region     text PRIMARY KEY,
  fetched_at timestamptz NOT NULL
);

CREATE TABLE catalogue_price_check (
  run_at    timestamptz NOT NULL,
  option_id text NOT NULL,
  region    text NOT NULL,
  ok        boolean NOT NULL,
  reason    text NOT NULL DEFAULT '',
  PRIMARY KEY (run_at, option_id, region)
);

GRANT SELECT, INSERT ON aws_price_rate TO {APP_ROLE};
GRANT UPDATE (fetched_at) ON aws_price_rate TO {APP_ROLE};
GRANT SELECT, INSERT ON aws_spot_price TO {APP_ROLE};
GRANT SELECT, INSERT ON aws_spot_fetch TO {APP_ROLE};
GRANT UPDATE (fetched_at) ON aws_spot_fetch TO {APP_ROLE};
GRANT SELECT, INSERT ON catalogue_price_check TO {APP_ROLE};
"""

DOWNGRADE = """
DROP TABLE IF EXISTS catalogue_price_check;
DROP TABLE IF EXISTS aws_spot_fetch;
DROP TABLE IF EXISTS aws_spot_price;
DROP TABLE IF EXISTS aws_price_rate;
"""


def upgrade() -> None:
    run_sql(UPGRADE)


def downgrade() -> None:
    run_sql(DOWNGRADE)

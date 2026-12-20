"""List cost and Savings Plan / RI covered cost on the bill rows (ADR-024 A1 and X9; S5b PR 2).

``cost_resource_daily`` and ``map_cost`` gain:

- ``list_cost_usd``: Σ FOCUS ``ListCost`` (CUR 2.0 ``pricing_public_on_demand_cost``) over the
  row's bill lines. ADR-024's price check and gate compare list with list (A1).
- ``sp_effective_usd`` and ``ri_effective_usd``: Σ ``EffectiveCost`` over the row's bill lines
  whose ``CommitmentDiscountType`` is "Savings Plan", and "Reservation". ADR-024 §4.6's
  utilisation check needs the commitment spend on each line (X9), apart, because a Savings
  Plan and an RI carry over to different targets (plan Task 17's portability table).

The definition is plan amendment X9: ``cloudoptics-reports/costmap-s5b-sdd/
plan-2026-12-17-deployment-models-s5b.md``, Task 3, "X9 (new amendment)"; recorded in ADR-024's
amendments by plan Task 40.

All three are nullable with no default: PostgreSQL adds them without rewriting the table ("If no
DEFAULT is specified, NULL is used. In neither case is a rewrite of the table required.",
postgresql.org/docs/16/sql-altertable.html, read 20 Dec 2026), so the ACCESS EXCLUSIVE lock is
held only for the catalogue change. No backfill (A1b, forward-only): rows loaded before this
read null, which the code treats as "couldn't check"; a reload of the month fills them
(``ingestion/reload.py`` compares them; owner action O12).

**If the lock times out** (``lock_timeout`` below: an ingest held the table for over 10 s),
the migration fails, nothing is changed, and the deployment fails with the old version still
serving: the App Platform ``migrate`` PRE_DEPLOY job does not retry (docs/11g §"Normal
deploy"). Re-run the migration: run the **Deploy staging** workflow again (or
``alembic -c apps/api/alembic.ini upgrade head`` as ``doadmin``), ideally between ingests.

Revision ID: 0060
Revises: 0059
"""

from cloudoptics.platform.migration_sql import run_sql

revision = "0060"
down_revision = "0059"
branch_labels = None
depends_on = None

# The lock waits behind a running ingest's writes, and every read queues behind a waiting
# ACCESS EXCLUSIVE request: give up after 10 s rather than stall reads (re-run: see above).
UPGRADE = """
SET LOCAL lock_timeout = '10s';
ALTER TABLE cost_resource_daily
  ADD COLUMN list_cost_usd numeric(18, 6),
  ADD COLUMN sp_effective_usd numeric(18, 6),
  ADD COLUMN ri_effective_usd numeric(18, 6);
ALTER TABLE map_cost
  ADD COLUMN list_cost_usd numeric(18, 6),
  ADD COLUMN sp_effective_usd numeric(18, 6),
  ADD COLUMN ri_effective_usd numeric(18, 6);
"""

DOWNGRADE = """
SET LOCAL lock_timeout = '10s';
ALTER TABLE map_cost
  DROP COLUMN IF EXISTS ri_effective_usd,
  DROP COLUMN IF EXISTS sp_effective_usd,
  DROP COLUMN IF EXISTS list_cost_usd;
ALTER TABLE cost_resource_daily
  DROP COLUMN IF EXISTS ri_effective_usd,
  DROP COLUMN IF EXISTS sp_effective_usd,
  DROP COLUMN IF EXISTS list_cost_usd;
"""


def upgrade() -> None:
    run_sql(UPGRADE)


def downgrade() -> None:
    run_sql(DOWNGRADE)

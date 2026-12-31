# ADR-004: PostgreSQL, Spaces/Parquet and DuckDB; ClickHouse at a scale trigger

**Status:** Proposed. As of 31 Dec 2026 only the PostgreSQL part is built; Spaces/Parquet and DuckDB are planned, not built (see "As built").

## Context

Cost data is append-heavy and analytical; tenancy needs strong isolation; the team cannot run a data warehouse at launch.

## Decision

DO Managed PostgreSQL 16+ with row-level security for operational data and daily aggregates; normalised FOCUS-aligned Parquet on DO Spaces; DuckDB embedded in workers for normalisation and bounded drill-downs. Move to ClickHouse behind `CostQueryService` when `cost_daily` passes about 1B rows or p95 query time passes 2 s.

## Consequences

One managed database also hosts the job queue. DuckDB is single-process, so concurrency comes from pre-aggregating into Postgres.

## As built (checked against main, 31 Dec 2026)

- **Built:** DigitalOcean Managed PostgreSQL 16 with row-level security for operational data and the daily aggregates (`cost_daily`, `cost_resource_daily`), and the job queue in the same database (ADR-003).
- **Planned, not built as of 31 Dec 2026: Spaces/Parquet.** Nothing is written to DigitalOcean Spaces. The worker downloads the customer's bill files (CUR 2.0 Parquet) from the customer's S3 bucket one at a time into a temporary folder, reads each in batches with pyarrow, adds its rows to the day totals in memory and deletes it before the next (`ingestion/pipeline.py`, `load_export`). The totals are written to PostgreSQL once the whole export version is read (`ingestion/service.py`, `_store`). Raw bill files are not kept. Normalised FOCUS Parquet is written only when `CLOUDOPTICS_NORMALISED_DIR` is set, which is for local development; staging and production keep the aggregates in PostgreSQL only (`platform/settings.py`, `normalised_dir`).
- **Planned, not built as of 31 Dec 2026: DuckDB.** It is not a dependency (`apps/api/pyproject.toml`); drill-downs read PostgreSQL.
- **ClickHouse** stays a scale trigger, as decided.

## Alternatives considered

BigQuery or Snowflake (another cloud, egress cost); TimescaleDB (extension availability on DO to confirm).

## References

docs/09 §2, docs/11a §2.3 and §4

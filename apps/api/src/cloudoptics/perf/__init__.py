"""Performance testing for PRD v2 stage 3a and the §8 performance bar (ADR-026).

- ``workload``: the workload model (expected volume, 3 times expected, route mix), as code so
  the seeder, the k6 scenarios (``apps/e2e/load/workload.json``) and ADR-026 cannot disagree.
- ``seed``: 13 months of synthetic FOCUS cost rows for many workspaces, written to the real
  ingestion tables under row-level security. Refuses any database that is not local unless
  told the exact host; never run by the app.
- ``gate``: the CI performance gate: the Overview's own SQL, run through the real routes and
  explained with ``EXPLAIN (ANALYZE, BUFFERS)``, against a time budget derived from the 2 s bar.
- ``soak``: the verdict on a soak run (latency drift, memory, restarts, pool probe).

None of this is imported by the API or the worker.
"""

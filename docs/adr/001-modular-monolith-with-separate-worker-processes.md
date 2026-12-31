# ADR-001: Modular monolith with separate worker processes

**Status:** Accepted

## Context

A team of about 8 must ship an MVP in 15 weeks. The domain has clear areas (connectors, ingestion, analysis, recommendations, FX, budgets) but low request volume at launch. Microservices would add network, deployment and data-consistency costs before they pay off.

## Decision

One Python codebase with strict module boundaries (docs/09 §1.1): each module owns its tables and exposes an internal interface, with no cross-module table access. It runs as several processes from the same image: `api`, `worker`, `scheduler` and `renderer`.

## As built (checked against main, 31 Dec 2026)

The image runs two long-lived processes, `api` and `worker` (`python -m cloudoptics.worker`), and the `migrate` pre-deploy job (`infra/digitalocean/app.yaml`). The separate `scheduler` and `renderer` processes are **planned, not built as of 31 Dec 2026**:

- **Scheduling.** The periodic jobs (`@blueprint.periodic(cron=...)` in the job modules) are deferred by the worker process itself. Procrastinate's documentation: "Workers are responsible for deferring periodic tasks." (How-to "Launch a task periodically", https://procrastinate.readthedocs.io/en/stable/howto/advanced/cron.html, read 31 Dec 2026.)
- **Rendering.** There is no server-side renderer. Reports have a print layout, and the browser prints them or saves them as PDF (`reporting/monthly.py`, `apps/web/src/pages/applications/report.print.css`); diagram exports are built in the browser (ADR-023 §7, "Stage 4 amendments (cost map S4 PR B)").
- **Module boundaries.** No import-linter rules exist in the repository (no configuration and no CI step); boundaries are kept in review, plus a few targeted import tests (for example `test_only_narrative_imports_anthropic`, `test_no_llm_or_write_calls_in_costmap`, `test_no_aws_or_database_imports`).

## Consequences

Simple deploys and refactors, and one transaction scope for transactional job enqueue. Module boundaries must be enforced in review and with import-linter rules (Sprint 1). A module can be split into a service later if its scaling profile diverges.

## Alternatives considered

Microservices per domain (too much operational overhead for the team size); a single process (cannot scale ingestion separately from the API).

## References

docs/09 §1.1, Phase 9 D1

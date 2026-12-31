# ADR-009: Grafana Cloud, Sentry and PostHog for observability

**Status:** Proposed. Planned, not built as of 31 Dec 2026 (see "As built").

## Context

A small team needs logs, metrics, traces, error tracking and product analytics without running them.

## Decision

OpenTelemetry instrumentation; Grafana Cloud (Loki, Mimir, Tempo, alerting); Sentry with PII scrubbing; PostHog EU for product events and feature flags behind an OpenFeature interface. No full session replay (privacy posture, docs/12 §5).

## Consequences

Managed and vendor-neutral at the instrumentation layer. Costs grow with volume; sampling is set per environment.

## As built (checked against main, 31 Dec 2026)

None of this decision is built as of 31 Dec 2026: OpenTelemetry, Grafana Cloud, Sentry, PostHog and OpenFeature are not direct dependencies of the API, the app or the public site (only `opentelemetry-api` arrives in `uv.lock`, through `anthropic` and `fastapi`, with no SDK or exporter), and nothing sends data to them. What runs instead:

- Alert rules in `infra/digitalocean/app.yaml` and two DigitalOcean Uptime checks in `infra/digitalocean/provision.py` (`uptime_checks`), applied by Staging setup (docs/11g §4.3); the on-call rota is set out in docs/11g §4.2.
- The application's own logs, read in App Platform's log viewer (`doctl apps logs`, docs/11g RB-12).
- Product analytics for design partners from our own tables, with no third-party tracker (ADR-034); the public site loads no third-party scripts (ADR-016).
- Feature switches are server settings (`CLOUDOPTICS_*`, docs/11g RB-18), not OpenFeature flags.

## Alternatives considered

Self-hosted kube-prometheus-stack and Loki (cheaper at scale, more operations).

## References

docs/11a §7

# ADR-008: DOKS, Helm, Argo CD and Terraform

**Status:** Proposed; **production hosting superseded by [ADR-036](036-production-environment.md) (25 Dec 2026)**. The founder decided production is a second DigitalOcean App Platform app with its own managed PostgreSQL, not DOKS. The image-signing part stands and is built: cosign keyless signing in `.github/workflows/container.yml`, verified before every staging deploy and before every production promotion and setup (App Platform has no admission controller, so the deploy workflows do the check Kyverno would have done; docs/11g §4.4). A production rollback redeploys a digest that was verified when it was promoted; it does not verify the signature again (ADR-036 §4).

## Context

The stakeholder chose DigitalOcean. Workers need queue-depth autoscaling and controlled egress.

## Decision

DOKS (LON1 primary, AMS3 secondary) with `general` and `workers` node pools, KEDA on queue depth, Helm charts deployed by Argo CD, Terraform 1.x (OpenTofu-compatible) for DO, AWS, Cloudflare and GitHub. Kyverno admission policies; cosign keyless signing.

## Superseded in part (25 Dec 2026)

DOKS, node pools, KEDA, Helm, Argo CD and Terraform are not used: staging runs on App Platform (ADR-013) and production will too (ADR-036), each environment in its own DigitalOcean team. Queue-depth autoscaling is replaced by manual sizing (docs/11g §4.5); controlled egress is not available on App Platform beyond a dedicated egress IP. Kept: cosign keyless signing, and verification of the signature before a deploy.

## Consequences

Auditable GitOps deploys with easy rollback. Needs Kubernetes skills; the fallback is DO App Platform.

## Alternatives considered

DO App Platform (no KEDA, weaker egress control); Pulumi or CDK.

## References

docs/11a §6

# ADR-006: WorkOS AuthKit for authentication

**Status:** Proposed — Sprint 0 spike vs Keycloak

## Context

We need email/password, Google, MFA now and SAML/OIDC SSO with SCIM for v1 enterprise buyers, without building auth.

## Decision

WorkOS AuthKit hosted login. We keep our own user and tenant tables and store only `auth_subject`, so we can leave.

## Consequences

Fast to integrate; cost scales with SSO connections. Final choice depends on the spike (docs/spikes/sprint-0.md, ADM-1).

## Note, 26 Dec 2026: how the API checks a WorkOS token

- The signature (RS256, the environment's keys), `exp`, `sub` and `iss` are required. The issuer must equal, exactly, the one WorkOS publishes for our client in its OpenID discovery document (`/user_management/<client_id>/.well-known/openid-configuration`), read once an hour; if a later read fails, the last one stands in. An environment whose tokens use another WorkOS issuer mode sets `CLOUDOPTICS_WORKOS_ISSUER` to its issuer instead (optional; empty means the published one).
- `client_id` must be ours. WorkOS adds no `aud` by default; a token that carries one (a JWT template) must name our client ID in it.
- Staff routes also read the token's session (`sid`) from the WorkOS sessions API (ADR-010 note, 26 Dec 2026).

## Alternatives considered

Keycloak or Zitadel self-hosted (no per-user cost, more operations); Auth0 (higher cost); Clerk; Cognito.

## References

docs/11a §8

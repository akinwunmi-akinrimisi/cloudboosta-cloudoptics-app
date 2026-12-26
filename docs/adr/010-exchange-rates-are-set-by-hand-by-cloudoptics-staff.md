# ADR-010: Exchange rates are set by hand by Cloudoptics staff

**Status:** Decided 22 Oct 2026

## Context

Official and market naira rates diverge, and no feed covers every African currency reliably. Customers need to trust the local figures.

## Decision

Staff set rates in the platform admin console. A commercial feed is shown for reference and used only for a currency that has never had a manual rate; such values are flagged as estimated. Changes over 5% warn, over 10% need a second admin, and a rate older than 3 working days raises an alert.

## Consequences

Local figures are auditable and match what finance teams expect. Someone must own daily updates (open: PRD Q3).

## Alternatives considered

Automatic feed only (wrong for parallel-market currencies); tenant-set rates (possible later).

## Note, 25 Dec 2026: staff access to the rate desk

- Entering a rate (`POST /v1/admin/fx/rates`) needs Cloudoptics staff (`CLOUDOPTICS_PLATFORM_ADMIN_EMAILS`, verified email) whose session used multi-factor authentication, as the other staff routes do. WorkOS tokens do not say so themselves, so the API reads the token's session from the WorkOS sessions API: it must be active, not impersonated, and begun by password, email code or social sign-in after the person's authenticator app was enrolled (AuthKit asks for the code then). Any other staff session, SSO included, gets `401 mfa_required`; if WorkOS cannot be asked, 503 (26 Dec 2026). Every `/v1/admin` route now depends on one check, `identity.deps.staff_with_mfa`, and a test walks the route table for it, so a staff route added later cannot skip it.
- The rate history (`GET /v1/fx/rates`) names no staff member, to any caller: a manual rate's entrant is "Cloudoptics staff", a feed rate's is null. Who entered a rate stays in the platform audit log (`fx_rate.set`). Migration 0089 removes the clause 0041 added so that every session could read the entrants' user rows. The staff console keeps its own scope (`app.support_console`, 0035 and 0041).

Sources (read 25 Dec 2026):
- OWASP ASVS 4.0.3, V4 Access Control (4.1.3, 4.3.1): https://github.com/OWASP/ASVS/blob/v4.0.3/4.0/en/0x12-V4-Access-Control.md
- OWASP ASVS 4.0.3, V8 Data Protection (8.3.4): https://github.com/OWASP/ASVS/blob/v4.0.3/4.0/en/0x16-V8-Data-Protection.md
- OWASP ASVS 4.0.3, V7 Error Handling and Logging (7.1): https://github.com/OWASP/ASVS/blob/v4.0.3/4.0/en/0x15-V7-Error-Logging.md
- PostgreSQL 16, ALTER POLICY: https://www.postgresql.org/docs/16/sql-alterpolicy.html
- PostgreSQL 16, Row Security Policies: https://www.postgresql.org/docs/16/ddl-rowsecurity.html

## References

PRD FR-FX-01, -02, -06, -07

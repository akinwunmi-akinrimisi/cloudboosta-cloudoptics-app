# ADR-025: Legal pages behind two build switches, with their facts checked against the code

**Status:** Proposed 24 Dec 2026 (PRD v2 stage 3a). The PM approves the texts and the decisions in [docs/legal/decisions-for-pm.md](../legal/decisions-for-pm.md), then turns the switches on.

## Context

Stage 3a of the PRD v2 (docs/15_prd_v2.md §8) needs a privacy notice, terms of service, a data processing agreement (DPA) and a sub-processor list on the public site before the pilot. ARC AC9 needs Anthropic on the sub-processor list and in the privacy notice before the first pilot report. The texts depend on decisions only the PM can take: the legal entity, contacts, governing law, liability cap, retention periods (PRD §10 Q6) and transfer bases. Until then, nothing in them may look as if it is in force.

The site (apps/site, ADR-016) is static Astro. App Platform builds it from `apps/site/Dockerfile`; the GitHub Pages workflow publishes only the app's demo.

## Decision

1. **Two switches, both off by default, read at build time.**
   - `SITE_LEGAL_PAGES=on` builds `/privacy`, `/terms`, `/dpa` and `/subprocessors` and links them from a "Legal" list in every page's footer. Each page then carries a "Draft — not yet in force" banner, is `noindex`, and is left out of the sitemap.
   - `SITE_LEGAL_APPROVED=on` (only together with the first) removes the banner and the `noindex`, and lists the pages in the sitemap.
   - Anything but `on` (case and spaces ignored) is off, so a typo never publishes.
   - The Dockerfile declares both as `ARG …=off`. `infra/digitalocean/app.yaml` carries both as BUILD_TIME values `"off"` on the `site` component, where the owner turns them on.
   - **One source.** Only the integration reads them, from the build's environment (`process.env`), and it hands the result to `src/config.ts` as a Vite `define` (`__CLOUDOPTICS_LEGAL__`). The routes, the footer, the banner, `noindex` and the sitemap therefore always agree. `src/config.ts` never reads them from `import.meta.env`, which Vite also fills from `.env` files; a `.env` file in `apps/site` that sets a switch fails the build. A root `.dockerignore` keeps `.env` files out of every image (each Dockerfile is built with the repository root as its context).
2. **The pages live outside `src/pages`.** They are in `apps/site/src/legal` and are added by an integration (`scripts/legal-pages.mjs`, `injectRoute`) only when the first switch is on. With it off they are never compiled, so no route, link or sitemap entry can leak.
3. **Blanks are data, not prose.** Every open decision is an entry in `apps/site/src/data/legal.json` with a label, a recommended default, its source and `value: null`. The pages render a blank as a highlighted "[To be decided (Dn) …]". An approved build fails while any value is null, and names the ids.
4. **Facts are checked against the code.** Every number or setting the pages quote (regions, grace period, retention, support-access limits, report-wording defaults, browser storage keys) is in `legal.json` with the file and a pattern that finds it. The site test fails when the code changes and the text does not.
5. **The sub-processor list cannot drift.** The site test (`tests/vendor-scan.mjs`) classifies every host written after `http://` or `https://` in the API, the app and the App Platform spec (any quoting, f-strings and template literals; a host built from a variable must come from a listed file), every AWS service the API asks boto3 for (each named, with our own account limited to KMS and STS), and every runtime dependency of the API, app and site. A new host, AWS service or vendor SDK fails CI until someone decides whether it is a sub-processor; a test plants one of each to show it is caught. Each listed sub-processor names the file that proves it is used.
7. **What the pages say the code does not do is checked too.** For example, that nothing deletes the audit log, accounts or the email log yet, that only the rate limiter clears its counters, and which tables a workspace deletion keeps. When someone builds a purge job, the test fails until the text is updated.
6. **Anthropic is listed now** as "off unless a workspace admin turns it on", matching the code: `narrative_enabled` defaults to `False` service-wide, `tenant.narrative_enabled` defaults to `false` (migration 0072), and names are never sent.

## Consequences

- The PM can review the drafts on staging, with the banner, without them being indexed or in force.
- Approval is a data change plus a switch, and the build refuses to publish blanks.
- The site test builds the site three times (off, draft, approved), so the site CI job takes about a minute longer.
- A new external service in the API now needs a line in `legal.json`. That is intended: it is the review point for a new sub-processor (UK GDPR Art 28(2)).
- Retention periods the PM chooses may need purge jobs first; decisions-for-pm.md lists them.
- Gotcha found while building: Astro copies into `import.meta.env` only the private variables whose names appear in the file that reads them. The first draft named both switches in `src/config.ts` to get round it; review round 1 replaced that with the single source above, because a stray `.env` file could then have turned approval on in `config.ts` alone.

## Alternatives considered

- **Pages in `src/pages` with a flag in each page.** Rejected: the route would still exist in every build, and a forgotten check would publish it.
- **One switch.** Rejected: the PM needs to read the drafts on the real site before they are in force.
- **Drafts in the sitemap.** Rejected: a sitemap invites indexing of text that is not in force, and the site checks require every indexable page to be in the sitemap.

## Sources (read 24 Dec 2026)

- Astro, environment variables: https://docs.astro.build/en/guides/environment-variables/
- Astro, integration API (`injectRoute`): https://docs.astro.build/en/reference/integrations-reference/
- DigitalOcean App Platform, environment variables (BUILD_TIME values become Docker build arguments, declared with `ARG`): https://docs.digitalocean.com/products/app-platform/how-to/use-environment-variables/
- Vite, shared options (`define`: "statically replaced during build", JSON-serialisable values): https://vite.dev/config/shared-options.html#define
- Docker, build context (`.dockerignore` is read from the root of the context; a `<Dockerfile>.dockerignore` takes precedence): https://docs.docker.com/build/concepts/context/
- WCAG 2.2: https://www.w3.org/TR/WCAG22/
- UK GDPR Art 13, 14, 28 and 33: https://www.legislation.gov.uk/eur/2016/679/article/13 (and /14, /28, /33)
- Nigeria Data Protection Act 2023: https://ndpc.gov.ng/wp-content/uploads/2024/03/Nigeria_Data_Protection_Act_2023.pdf
- NDPC GAID 2025: https://ndpc.gov.ng/wp-content/uploads/2025/07/NDP-ACT-GAID-2025-MARCH-20TH.pdf
- The full list, with the vendor pages, is in [docs/legal/sources.md](../legal/sources.md).

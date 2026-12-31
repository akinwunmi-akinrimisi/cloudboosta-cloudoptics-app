# ADR-005: React SPA: Vite, TanStack, Tailwind, Radix, ECharts

**Status:** Proposed. As of 31 Dec 2026 part of it is built; Zustand, Radix, TanStack Table, ECharts and openapi-fetch are planned, not built (see "As built").

## Context

The app is authenticated and data-dense. It must load on 3G-class networks: the initial JS budget is 300 KB gzipped (PRD FR-UI-10).

## Decision

React 19 + TypeScript strict, Vite, TanStack Router (filters in the URL), TanStack Query, Zustand, Tailwind 4 with Cloudoptic design tokens, Radix primitives (shadcn pattern), TanStack Table, Apache ECharts, openapi-fetch client. Vitest + Testing Library; oxlint for linting (Vite's current default and much faster than ESLint). CI enforces the bundle budget.

## Consequences

No AG Grid licence; grouping happens on the server (a pattern confirmed by the Flexera teardown, docs/12 §6.5).

## As built (checked against `apps/web/package.json` and the imports in `apps/web/src`, 31 Dec 2026)

- **Built:** React 19 with TypeScript, Vite, TanStack Router, TanStack Query, Tailwind 4 with the design tokens (`packages/design-tokens`), Vitest with Testing Library, oxlint, and the bundle budget in CI (`scripts/check-bundle-size.mjs`). Also in use, not named above: `elkjs` for the cost map diagram layout (ADR-023, S4-F1), `lucide-react` icons and WorkOS `authkit-react` for sign-in (ADR-006).
- **Planned, not built as of 31 Dec 2026:** Zustand, Radix, TanStack Table, Apache ECharts and openapi-fetch are not dependencies and are not imported.
  - Charts are drawn by hand as SVG (`components/charts.tsx`, `pages/applications/BreakEvenChart.tsx`).
  - Buttons, fields and dialogs are the app's own components (`components/ui.tsx`, `components/overlay.tsx`); tables are plain HTML `<table>` elements.
  - API types are written by hand (`api/types.ts`, which says generated OpenAPI types replace them once the contract settles, and per area in files such as `api/costmap.ts` and `api/deploy.ts`), and the client is a `fetch`-based class (`HttpApi` in `api/http.ts`).

## Alternatives considered

Next.js (no SSR need); MUI or Ant Design (heavy, hard to brand); AG Grid (licence, bundle size).

## References

docs/11a §3, docs/12 §6.5

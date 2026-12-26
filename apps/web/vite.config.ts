import tailwindcss from '@tailwindcss/vite'
import react from '@vitejs/plugin-react'
import type { Plugin } from 'vite'
import { defineConfig } from 'vitest/config'

import { contentSecurityPolicy } from './scripts/content-security-policy.mjs'
import { forbidDemoApi } from './scripts/forbid-demo-api.mjs'
import { leanBuild, loadedOnDemandOnly } from './scripts/lean-build.mjs'

// The demo (VITE_API_MODE=demo, served at /demo/ and mirrored on GitHub Pages) is sample data:
// search engines must not index it (SITE-14).
const demoNoindex = (): Plugin => ({
  name: 'cloudoptics-demo-noindex',
  transformIndexHtml: () =>
    process.env.VITE_API_MODE === 'demo'
      ? [{ tag: 'meta', attrs: { name: 'robots', content: 'noindex, nofollow' }, injectTo: 'head' }]
      : [],
})

// Lazy routes that are used together share one chunk. The size budget (scripts/check-bundle-size.mjs)
// adds up every chunk's own gzip, and each chunk repeats its cross-chunk import list and cannot reuse
// the others' text, so 34 chunks cost about 17 KB more than the same code in a few. Splitting by area
// keeps the first load as it was. Visiting one page of an area fetches the whole area once (first
// visit only; see the PR for the per-route cost); pages outside the areas keep their own chunks.
// Four groups, highest priority first, because a module belongs to the first group that wants it:
//   initial      everything the first load needs (`$initial`), so no area can pull it into a lazy chunk;
//   lazy-common  what two lazy owners need, one of them an area, so no area loads another area or an
//                outside page loads one; worked out from the module graph below, not listed by hand;
//   AzureConnect the Azure connect pages: AzureSetupAgain imports AzureConnect, so it never loads
//                without it, and one chunk costs less than two (BUNDLE-2);
//   area-*       the routes of one area.
// scripts/check-bundle-size.mjs fails the build if an area chunk is reached from the first load, from a
// page outside it, or from another area. `includeDependenciesRecursively` stays at its default, except
// on AzureConnect: there it is false, so the group takes only the two pages and not what they import. A
// module the Azure pages share with another page (ConnectInvite) then goes to a chunk of its own instead
// of pulling the Azure chunk into that page, and loadedOnDemandOnly fails the build if any chunk imports
// the Azure chunk statically, which also keeps it out of any chunk cycle.
// Rolldown docs, read 25 and 30 Dec 2026: https://rolldown.rs/reference/TypeAlias.CodeSplittingGroup
const LAZY_AREAS: Record<string, RegExp> = {
  // Cost map and deploy flow: /applications and everything under it.
  applications: /[\\/]src[\\/]pages[\\/](Applications\.tsx|applications[\\/])/,
  // The spend pages: costs, budgets, anomalies, commitments, reports.
  spend: /[\\/]src[\\/]pages[\\/](Costs|Budgets|Anomalies|Reports|Commitments)\.tsx/,
  // Cloudboosta staff only.
  staff: /[\\/]src[\\/]pages[\\/]staff[\\/]/,
  // The data-location map and region planner (PRD v2 LOC, ADR-035): off unless the deployment turns it on.
  location: /[\\/]src[\\/]pages[\\/]location[\\/]/,
  // Plans and billing (ADR-032): admins only, behind its setting.
  billing: /[\\/]src[\\/]pages[\\/]billing[\\/]/,
}

// Modules that two or more lazy owners need (an owner is one area, or one lazy route or chunk that is
// not in an area). They go in one shared chunk, so no area has to load another area to get them. This
// is worked out from the module graph here, so it follows the code; the size check fails (see
// scripts/check-bundle-size.mjs) if a chunk still reaches into an area it should not.
const sharedByLazyOwners = new Set<string>()
const collectSharedModules = (): Plugin => ({
  name: 'cloudoptics-collect-shared-lazy-modules',
  buildEnd() {
    sharedByLazyOwners.clear()
    // A lazy module the area's own folders do not hold (the diagram's exports) belongs to an area only
    // if every module that imports it with `import()` is in that area; loaded from anywhere else it is
    // its own owner, so what it shares with the area goes to lazy-common (the safe default).
    const importers = new Map<string, Set<string | null>>()
    for (const id of this.getModuleIds()) {
      for (const lazy of this.getModuleInfo(id)?.dynamicallyImportedIds ?? []) {
        importers.set(lazy, (importers.get(lazy) ?? new Set()).add(lazyArea(id)))
      }
    }
    const entries = new Map<string, string>()
    for (const [lazy, from] of importers) {
      const only = from.size === 1 ? [...from][0] : null
      entries.set(lazy, lazyArea(lazy) ?? only ?? lazy)
    }
    const owners = new Map<string, Set<string>>()
    for (const [entry, owner] of entries) {
      // The walk goes through modules the first load already holds, not only lazy ones: a barrel file
      // (lucide-react's index, react-query's index) is first-load code, but the module behind it that
      // two areas both use (an icon) is not. Stopping at first-load modules under-captures arrow-left
      // and chevron-right, and the size check then fails with three area-to-area imports.
      const seen = new Set<string>()
      const walk = (id: string) => {
        if (seen.has(id)) return
        seen.add(id)
        const set = owners.get(id) ?? new Set<string>()
        owners.set(id, set.add(owner))
        for (const next of this.getModuleInfo(id)?.importedIds ?? []) walk(next)
      }
      walk(entry)
    }
    // Only what an area would otherwise swallow: shared modules no area touches stay where they are.
    for (const [id, set] of owners) {
      if (set.size > 1 && [...set].some((o) => o.startsWith('area-'))) sharedByLazyOwners.add(id)
    }
  },
})
const lazyArea = (id: string): string | null => {
  for (const [name, pattern] of Object.entries(LAZY_AREAS)) if (pattern.test(id)) return `area-${name}`
  return null
}

export default defineConfig({
  // Where the build is served (docs/14 §7.2): /app/ on staging, /demo/ for the demo, the
  // repository path on GitHub Pages, / in development and tests.
  base: process.env.VITE_BASE ?? '/',
  plugins: [react(), tailwindcss(), demoNoindex(), contentSecurityPolicy(), collectSharedModules(), forbidDemoApi()],
  build: {
    rolldownOptions: {
      // Build-only trims that keep behaviour, wording and markup as they are, and the check that keeps
      // the Azure chunk loaded on demand (scripts/lean-build.mjs).
      plugins: [...leanBuild(), loadedOnDemandOnly('AzureConnect')],
      output: {
        codeSplitting: {
          groups: [
            { name: 'initial', tags: ['$initial'], priority: 10 },
            { name: 'lazy-common', priority: 5, test: (id) => sharedByLazyOwners.has(id) },
            {
              name: 'AzureConnect',
              priority: 4,
              includeDependenciesRecursively: false,
              test: /[\\/]src[\\/]pages[\\/](AzureSetupAgain|connect[\\/]AzureConnect)\.tsx$/,
            },
            { name: lazyArea, test: (id) => lazyArea(id) !== null },
          ],
        },
      },
    },
  },
  // Development only: VITE_API_URL=/api (Codespaces, see scripts/dev-start.sh) sends API
  // calls through this server, so the API port can stay private. App Platform routes /api
  // the same way in staging.
  server: {
    proxy: {
      '/api': { target: 'http://localhost:8000', rewrite: (path) => path.replace(/^\/api/, '') },
    },
  },
  test: {
    environment: 'jsdom',
    globals: true,
    setupFiles: ['./src/test-setup.ts'],
  },
})

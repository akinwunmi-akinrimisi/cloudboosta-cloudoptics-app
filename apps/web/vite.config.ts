import tailwindcss from '@tailwindcss/vite'
import react from '@vitejs/plugin-react'
import type { Plugin } from 'vite'
import { defineConfig } from 'vitest/config'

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
// adds up every chunk's own gzip, and each chunk repeats the cross-chunk import list and cannot reuse
// the others' text, so 33 small chunks cost about 17 KB more than the same code in a few. Splitting
// by area keeps the first load as it was; it only makes a visit to one page of an area fetch the
// others once. Other pages keep their own chunk. Route modules the first load already needs stay in
// it (the `$initial` group below); without that group a shared module (words.ts) would move into an
// area chunk and drag the whole area into the first load, which the first-load budget catches.
const LAZY_AREAS: Record<string, RegExp> = {
  // Cost map and deploy flow: /applications and everything under it.
  applications: /[\\/]src[\\/]pages[\\/](Applications\.tsx|applications[\\/])/,
  // The spend pages: costs, budgets, anomalies, commitments, reports.
  spend: /[\\/]src[\\/]pages[\\/](Costs|Budgets|Anomalies|Reports|Commitments)\.tsx/,
  // Cloudboosta staff only.
  staff: /[\\/]src[\\/]pages[\\/]staff[\\/]/,
}
const lazyArea = (id: string): string | null => {
  for (const [name, pattern] of Object.entries(LAZY_AREAS)) if (pattern.test(id)) return `area-${name}`
  return null
}

export default defineConfig({
  // Where the build is served (docs/14 §7.2): /app/ on staging, /demo/ for the demo, the
  // repository path on GitHub Pages, / in development and tests.
  base: process.env.VITE_BASE ?? '/',
  plugins: [react(), tailwindcss(), demoNoindex()],
  build: {
    rolldownOptions: {
      output: {
        codeSplitting: {
          groups: [
            { name: 'initial', tags: ['$initial'], priority: 10 },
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

// The two build switches for the legal pages (ADR-025). They have one source: the build's own
// environment (process.env), read once by scripts/legal-pages.mjs, which hands the result to
// src/config.ts as the compile-time constant below. src/config.ts never reads them from
// import.meta.env, so a stray .env file cannot switch anything on. Both are off unless set to
// "on", so a typo leaves the pages out rather than publishing them:
//   SITE_LEGAL_PAGES=on     builds /privacy, /terms, /dpa and /subprocessors, links them from the
//                           footer, and shows the "Draft — not yet in force" banner (noindex)
//   SITE_LEGAL_APPROVED=on  removes the banner and lists the pages in the sitemap; it has no
//                           effect while SITE_LEGAL_PAGES is off, and the build fails while any
//                           decision in src/data/legal.json is still blank

/** The constant that carries the resolved switches into src/config.ts (a Vite define). */
export const DEFINE = '__CLOUDOPTICS_LEGAL__'

/** The pages, in footer order. Each file is in src/legal, outside src/pages. */
export const LEGAL_PAGES = [
  { path: '/privacy', file: 'privacy.astro', label: 'Privacy notice' },
  { path: '/terms', file: 'terms.astro', label: 'Terms of service' },
  { path: '/dpa', file: 'dpa.astro', label: 'Data processing agreement' },
  { path: '/subprocessors', file: 'subprocessors.astro', label: 'Sub-processors' },
]

const isOn = (value) => typeof value === 'string' && value.trim().toLowerCase() === 'on'

/**
 * @param {Record<string, string | undefined>} env
 * @returns {{ pages: boolean, approved: boolean, draft: boolean }}
 */
export function legalSwitches(env) {
  const pages = isOn(env.SITE_LEGAL_PAGES)
  const approved = pages && isOn(env.SITE_LEGAL_APPROVED)
  return { pages, approved, draft: pages && !approved }
}

/**
 * The ids of the decisions that have no value yet.
 * @param {Record<string, { value: unknown }>} decisions
 * @returns {string[]}
 */
export function unresolved(decisions) {
  return Object.entries(decisions)
    .filter(([, d]) => typeof d.value !== 'string' || d.value.trim() === '')
    .map(([id]) => id)
}

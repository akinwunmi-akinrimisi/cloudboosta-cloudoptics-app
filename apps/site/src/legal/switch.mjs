// The two build switches for the legal pages (ADR-025), read by astro.config.mjs (process.env)
// and by src/config.ts (import.meta.env). Both are off unless set to "on", so a typo leaves the
// pages out rather than publishing them:
//   SITE_LEGAL_PAGES=on     builds /privacy, /terms, /dpa and /subprocessors, links them from the
//                           footer, and shows the "Draft — not yet in force" banner (noindex)
//   SITE_LEGAL_APPROVED=on  removes the banner and lists the pages in the sitemap; it has no
//                           effect while SITE_LEGAL_PAGES is off, and the build fails while any
//                           decision in src/data/legal.json is still blank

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

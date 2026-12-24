// The text and background colours that the site's own CSS gives an element, as token names, so
// scripts/check-a11y.mjs can check them against the contrast pairs (WCAG 2.2 SC 1.4.3). jsdom
// does no layout, so axe cannot measure these; reading the rule is the next best thing.

/** The declarations of every rule whose selector list includes `selector` exactly, in order. */
function declarations(css, selector) {
  const out = {}
  for (const m of css.replace(/\/\*[\s\S]*?\*\//g, '').matchAll(/([^{}]+)\{([^{}]*)\}/g)) {
    if (!m[1].split(',').map((s) => s.trim()).includes(selector)) continue
    for (const d of m[2].matchAll(/([\w-]+)\s*:\s*([^;]+)/g)) out[d[1]] = d[2].trim()
  }
  return out
}

const token = (value) => value?.match(/^var\((--[\w-]+)\)$/)?.[1]

/**
 * The colour tokens of `selector`, falling back on the rule for each base selector in `from`
 * (for `mark.blank`, the rule for `mark`).
 * @returns {{ fg: string | undefined, bg: string | undefined }}
 */
export function colours(css, selector, from = []) {
  const merged = Object.assign({}, ...[...from, selector].map((s) => declarations(css, s)))
  return { fg: token(merged.color), bg: token(merged['background-color'] ?? merged.background) }
}

/** The elements of the legal pages that draw text on their own background. */
export const LEGAL_TEXT = [
  { selector: 'mark', from: [], use: 'highlighted text' },
  { selector: 'mark.blank', from: ['mark'], use: 'a blank on the draft legal pages' },
  { selector: '.draft-banner', from: [], use: 'the draft banner' },
]

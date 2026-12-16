// Colours for a diagram that leaves the app (SVG, PNG): always the light Clear Ledger values, so
// a viewer in dark mode still exports the customer's document in light (Review Focus 6). They
// equal the :root values of packages/design-tokens/clear-ledger.css (pinned by a test).
export const EXPORT_THEME = {
  card: '#ffffff',
  bg2: '#eef1f7',
  ink: '#0b1f4b',
  ink2: '#4b5876',
  bd2: '#c9d2e3',
  controlBorder: '#6b7895',
} as const

/** Web fonts don't load inside an SVG drawn as an image: exports use the system stack. */
export const EXPORT_FONT = "'Segoe UI', system-ui, -apple-system, 'Helvetica Neue', Arial, sans-serif"

/** On screen the same roles read the live tokens, so the drawing follows the theme. */
export const SCREEN_THEME = {
  card: 'var(--card)',
  bg2: 'var(--bg-2)',
  ink: 'var(--ink)',
  ink2: 'var(--ink-2)',
  bd2: 'var(--bd-2)',
  controlBorder: 'var(--control-border)',
} as const

export type Palette = { [K in keyof typeof EXPORT_THEME]: string }

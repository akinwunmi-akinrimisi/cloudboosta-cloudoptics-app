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

/**
 * On screen the same roles read the app's live tokens (packages/design-tokens/tokens.css, the
 * file the app loads), so the drawing follows the theme. A test checks each exists, light and
 * dark: an undefined variable paints black.
 */
export const SCREEN_THEME = {
  card: 'var(--surface-1)',
  bg2: 'var(--surface-2)',
  ink: 'var(--text-primary)',
  ink2: 'var(--text-secondary)',
  // Decorative box outlines: the app's hairline is too faint on a diagram, so the control border.
  bd2: 'var(--border-strong)',
  controlBorder: 'var(--border-strong)',
} as const

export type Palette = { [K in keyof typeof EXPORT_THEME]: string }

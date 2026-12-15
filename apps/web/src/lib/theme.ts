// The app follows the operating system's light or dark setting until a person picks one in the
// header toggle; the choice is remembered in this browser (localStorage) and set on <html> as
// data-theme, which packages/design-tokens/tokens.css reads.
export type ThemeChoice = 'light' | 'dark'

const KEY = 'cloudoptics.theme'

export function storedTheme(): ThemeChoice | null {
  try {
    const v = localStorage.getItem(KEY)
    return v === 'light' || v === 'dark' ? v : null
  } catch {
    return null
  }
}

/** What is on screen now: the saved choice, else the system setting. */
export function currentTheme(): ThemeChoice {
  const saved = storedTheme()
  if (saved) return saved
  return window.matchMedia?.('(prefers-color-scheme: dark)').matches ? 'dark' : 'light'
}

export function applyStoredTheme(): void {
  const saved = storedTheme()
  if (saved) document.documentElement.dataset.theme = saved
  else delete document.documentElement.dataset.theme
}

export function saveTheme(choice: ThemeChoice): void {
  document.documentElement.dataset.theme = choice
  try {
    localStorage.setItem(KEY, choice)
  } catch {
    // Private browsing: the choice lasts until the tab closes.
  }
}

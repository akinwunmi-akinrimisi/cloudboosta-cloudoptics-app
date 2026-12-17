import { useEffect, useState } from 'react'

import { currentTheme, type ThemeChoice } from '../lib/theme'

/** The theme on screen now, following the header toggle (data-theme) and the system setting. */
export function useTheme(): ThemeChoice {
  const [theme, setTheme] = useState<ThemeChoice>(currentTheme)
  useEffect(() => {
    const update = () => setTheme(currentTheme())
    const observer = new MutationObserver(update)
    observer.observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme'] })
    const query = window.matchMedia?.('(prefers-color-scheme: dark)')
    query?.addEventListener('change', update)
    return () => {
      observer.disconnect()
      query?.removeEventListener('change', update)
    }
  }, [])
  return theme
}

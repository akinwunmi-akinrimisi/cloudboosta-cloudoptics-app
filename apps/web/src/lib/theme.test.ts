import { beforeEach, describe, expect, it } from 'vitest'

import { applyStoredTheme, saveTheme, storedTheme } from './theme'

describe('theme choice', () => {
  beforeEach(() => {
    localStorage.clear()
    delete document.documentElement.dataset.theme
  })

  it('follows the system until a choice is saved', () => {
    applyStoredTheme()
    expect(document.documentElement.dataset.theme).toBeUndefined()
    expect(storedTheme()).toBeNull()
  })

  it('remembers the choice and applies it on the next visit', () => {
    saveTheme('dark')
    expect(document.documentElement.dataset.theme).toBe('dark')
    delete document.documentElement.dataset.theme
    applyStoredTheme()
    expect(document.documentElement.dataset.theme).toBe('dark')
  })
})

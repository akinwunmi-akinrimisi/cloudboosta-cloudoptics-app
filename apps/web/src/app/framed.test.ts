import { readFileSync } from 'node:fs'
import { join } from 'node:path'
import { afterEach, describe, expect, it } from 'vitest'

import { FRAMED_NOTICE, isFramed, showFramedNotice } from './framed'

describe('inside a frame the app does not start', () => {
  afterEach(() => {
    document.body.replaceChildren()
  })

  it('tells a framed page from a page in its own window', () => {
    const own = { top: null as unknown, self: null as unknown }
    own.top = own
    own.self = own
    expect(isFramed(own as unknown as Window)).toBe(false)
    expect(isFramed({ top: {}, self: {} } as unknown as Window)).toBe(true)
    const crossOrigin = Object.defineProperty({ self: {} }, 'top', {
      get() {
        throw new DOMException('Blocked a frame', 'SecurityError')
      },
    })
    expect(isFramed(crossOrigin as unknown as Window)).toBe(true)
    expect(isFramed(window)).toBe(false) // the test page itself is not framed
  })

  it('shows the notice and a link that opens the app in its own window', () => {
    const root = document.createElement('div')
    root.innerHTML = '<span>app</span>'
    document.body.append(root)
    showFramedNotice(root, 'https://app.example/costs?x=1')
    expect(root.querySelector('p')?.textContent).toBe(FRAMED_NOTICE)
    const link = root.querySelector('a')!
    expect(link.href).toBe('https://app.example/costs?x=1')
    expect(link.target).toBe('_blank')
    expect(link.rel).toBe('noopener noreferrer')
    expect(root.querySelector('span')).toBeNull()
  })

  it('the entry module checks for a frame before it renders anything', () => {
    const main = readFileSync(join(import.meta.dirname, '..', 'main.tsx'), 'utf8')
    const check = main.indexOf('isFramed(window)')
    expect(check).toBeGreaterThan(-1)
    expect(main.indexOf('createRoot(')).toBeGreaterThan(check)
    expect(main.indexOf('prefetchQuery(')).toBeGreaterThan(check)
  })
})

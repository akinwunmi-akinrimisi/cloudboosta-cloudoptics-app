import { cleanup, render, screen, waitFor } from '@testing-library/react'
import { useRef } from 'react'
import { afterEach, describe, expect, it } from 'vitest'

import { resetRouteFocus, useRouteFocus } from './routeFocus'

// The staff pages each mount their own layout (StaffLayout), so the page after the first is a
// layout's first run. Focus must move there too, whatever the router's timing.

function Layout({ path, title }: { path: string; title: string }) {
  const main = useRef<HTMLElement>(null)
  useRouteFocus(path, main)
  return (
    <main ref={main}>
      <h1>{title}</h1>
    </main>
  )
}

afterEach(() => {
  cleanup()
  resetRouteFocus()
})

describe('useRouteFocus', () => {
  it('the first page of a visit leaves focus alone; a page in a newly mounted layout gets it', async () => {
    const first = render(<Layout path="/staff/reviews" title="Reviews" />)
    await waitFor(() => expect(document.title).toBe('Reviews · Cloudoptics'))
    expect(document.activeElement).toBe(document.body)
    first.unmount()
    // A new layout, mounted straight on its own path (no render at the old path first).
    render(<Layout path="/staff/build-requests" title="Build requests" />)
    const h1 = screen.getByRole('heading', { level: 1, name: 'Build requests' })
    await waitFor(() => expect(document.activeElement).toBe(h1))
    expect(document.title).toBe('Build requests · Cloudoptics')
  })

  it('the same layout moving to a new path moves focus; staying on its path does not', async () => {
    const view = render(<Layout path="/a" title="A" />)
    await waitFor(() => expect(document.title).toBe('A · Cloudoptics'))
    view.rerender(<Layout path="/a" title="A" />)
    await new Promise((resolve) => setTimeout(resolve, 50))
    expect(document.activeElement).toBe(document.body)
    view.rerender(<Layout path="/b" title="B" />)
    await waitFor(() => expect(document.activeElement).toBe(screen.getByRole('heading', { level: 1, name: 'B' })))
  })
})

import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, RouterProvider } from '@tanstack/react-router'
import { cleanup, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { DemoApi } from '../api/demo'
import { ApiProvider } from '../app/context'
import { createAppRouter } from '../app/router'

// E2E-LCP: the chart, top spend and "What changed" are asked for with the summary, not after it.

function mount(api: DemoApi) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } })
  const router = createAppRouter({ api, queryClient }, createMemoryHistory({ initialEntries: ['/overview'] }))
  render(
    <ApiProvider api={api}>
      <QueryClientProvider client={queryClient}>
        <RouterProvider router={router} />
      </QueryClientProvider>
    </ApiProvider>,
  )
}

function spies() {
  const api = new DemoApi(0)
  api.openSample()
  return {
    api,
    daily: vi.spyOn(api, 'costDaily'),
    breakdown: vi.spyOn(api, 'costBreakdown'),
    changes: vi.spyOn(api, 'costChanges'),
  }
}

describe('Overview requests', () => {
  beforeEach(() => {
    localStorage.clear()
    sessionStorage.clear()
  })
  afterEach(() => {
    cleanup()
    vi.restoreAllMocks()
  })

  it('asks for the chart, top spend and changes while the summary is still on its way', async () => {
    const { api, daily, breakdown, changes } = spies()
    vi.spyOn(api, 'costSummary').mockReturnValue(new Promise(() => {}))
    const credits = vi.spyOn(api, 'getCredits')
    mount(api)
    await waitFor(() => expect(breakdown).toHaveBeenCalled())
    // The order is what a six-connection browser sends first: the chart and the sentences
    // go ahead of credits and top spend.
    const order = [daily, changes, credits, breakdown].map((s) => s.mock.invocationCallOrder[0] ?? 0)
    expect(order).toEqual([...order].sort((a, b) => a - b))
    expect(screen.queryByRole('heading', { name: 'What changed' })).toBeNull()
  })

  it('asks for each of them once: the cards read the same answers', async () => {
    const { api, daily, breakdown, changes } = spies()
    mount(api)
    expect(await screen.findByRole('heading', { name: 'What changed' })).toBeTruthy()
    expect(await screen.findByRole('img', { name: /^Daily spend/ })).toBeTruthy()
    expect([daily, breakdown, changes].map((s) => s.mock.calls.length)).toEqual([1, 1, 1])
  })
})

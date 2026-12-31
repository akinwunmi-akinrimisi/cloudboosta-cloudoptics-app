import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, RouterProvider } from '@tanstack/react-router'
import { cleanup, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { DemoApi } from '../api/demo'
import { ApiProvider } from '../app/context'
import { createAppRouter } from '../app/router'

// E2E-LCP: the chart, top spend and "What changed" are asked for with the summary, not after it.

function mount(api: DemoApi, queryClient = client()) {
  const router = createAppRouter({ api, queryClient }, createMemoryHistory({ initialEntries: ['/overview'] }))
  render(
    <ApiProvider api={api}>
      <QueryClientProvider client={queryClient}>
        <RouterProvider router={router} />
      </QueryClientProvider>
    </ApiProvider>,
  )
}

const client = (staleTime = 30_000) => new QueryClient({ defaultOptions: { queries: { retry: false, staleTime } } })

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

  it('asks for each of them once whatever the app-wide staleTime is', async () => {
    const { api, daily, breakdown, changes } = spies()
    mount(api, client(0))
    expect(await screen.findByRole('heading', { name: 'What changed' })).toBeTruthy()
    expect(await screen.findByRole('img', { name: /^Daily spend/ })).toBeTruthy()
    expect([daily, breakdown, changes].map((s) => s.mock.calls.length)).toEqual([1, 1, 1])
  })

  // S1: what the summary says will not show is not asked for, now or on a later refetch.
  it.each([
    ['waiting', [0, 0, 0]],
    ['provisional', [1, 1, 0]],
    ['ready', [1, 1, 1]],
  ] as const)('refetches only what a %s workspace shows', async (status, expected) => {
    const { api, daily, breakdown, changes } = spies()
    const me = await api.me()
    const tenantId = me.memberships[0]!.tenantId
    const summary = { ...(await api.costSummary(tenantId)), status }
    const asked = vi.spyOn(api, 'costSummary').mockResolvedValue(summary)
    const queryClient = client()
    mount(api, queryClient)
    await screen.findByRole('heading', { name: 'Overview' })
    await waitFor(() => expect(asked).toHaveBeenCalled())
    await waitFor(() => expect(queryClient.isFetching()).toBe(0))
    for (const spy of [daily, breakdown, changes]) spy.mockClear()
    // What a return to the window does: every query with an observer that is on asks again.
    await queryClient.refetchQueries({ type: 'active' })
    // costChanges asks the demo's costSummary itself: count the other three only by their own spies.
    expect([daily, breakdown, changes].map((s) => s.mock.calls.length)).toEqual(expected)
  })

  it('asks for nothing hidden when the summary is already known', async () => {
    const { api, daily, breakdown, changes } = spies()
    const me = await api.me()
    const tenantId = me.memberships[0]!.tenantId
    const summary = { ...(await api.costSummary(tenantId)), status: 'waiting' as const }
    vi.spyOn(api, 'costSummary').mockResolvedValue(summary)
    const queryClient = client()
    queryClient.setQueryData(['cost-summary', tenantId], summary)
    mount(api, queryClient)
    await screen.findByRole('heading', { name: 'Overview' })
    await waitFor(() => expect(queryClient.isFetching()).toBe(0))
    expect([daily, breakdown, changes].map((s) => s.mock.calls.length)).toEqual([0, 0, 0])
  })

  // A request made before the summary answered can come back empty, or after it. That answer
  // is not kept: when the bills land, the card asks again, however soon that is.
  it.each([
    ['before', 'the summary'],
    ['after', 'the summary'],
  ])('draws the chart when bills land, with the early answer back %s %s', async (when) => {
    const { api, daily, breakdown, changes } = spies()
    const me = await api.me()
    const tenantId = me.memberships[0]!.tenantId
    const ready = await api.costSummary(tenantId)
    let status: typeof ready.status = 'waiting'
    vi.spyOn(api, 'costSummary').mockImplementation(async () => ({ ...ready, status }))
    const none = { ...(await api.costDaily(tenantId)), points: [] }
    daily.mockClear()
    let answer = () => {}
    daily.mockReturnValueOnce(
      when === 'before' ? Promise.resolve(none) : new Promise((resolve) => (answer = () => resolve(none))),
    )
    const queryClient = client()
    mount(api, queryClient)
    await waitFor(() => expect(queryClient.getQueryData(['cost-summary', tenantId])).toBeTruthy())
    await waitFor(() => expect(queryClient.isFetching({ queryKey: ['cost-changes'] })).toBe(0))
    answer()
    await new Promise((r) => setTimeout(r, 0))
    status = 'ready'
    await queryClient.refetchQueries({ queryKey: ['cost-summary', tenantId] })
    expect(await screen.findByRole('img', { name: /^Daily spend/ })).toBeTruthy()
    expect(await screen.findByRole('heading', { name: 'What changed' })).toBeTruthy()
    await waitFor(() => expect(queryClient.isFetching()).toBe(0))
    expect([daily, breakdown, changes].map((spy) => spy.mock.calls.length)).toEqual([2, 2, 2])
  })

  it('asks for the changes again when a provisional workspace gets its first bill', async () => {
    const { api, changes } = spies()
    const me = await api.me()
    const tenantId = me.memberships[0]!.tenantId
    const ready = await api.costSummary(tenantId)
    let status: typeof ready.status = 'provisional'
    vi.spyOn(api, 'costSummary').mockImplementation(async () => ({ ...ready, status }))
    const queryClient = client()
    mount(api, queryClient)
    await waitFor(() => expect(queryClient.getQueryData(['cost-summary', tenantId])).toBeTruthy())
    await waitFor(() => expect(queryClient.isFetching()).toBe(0))
    status = 'ready'
    await queryClient.refetchQueries({ queryKey: ['cost-summary', tenantId] })
    expect(await screen.findByRole('heading', { name: 'What changed' })).toBeTruthy()
    expect(changes).toHaveBeenCalledTimes(2)
  })

  // N3, S4: the chart's room says what it is, and why the chart is not in it.
  it('names the room the chart is coming to, and says so when it cannot be loaded', async () => {
    const { api, daily } = spies()
    let fail: (reason: Error) => void = () => {}
    daily.mockReturnValue(new Promise((_, reject) => (fail = reject)))
    mount(api)
    const room = await screen.findByRole('status', { name: 'Daily spend chart' })
    expect(room.getAttribute('aria-busy')).toBe('true')
    expect(room.textContent).toContain('Loading…')
    fail(new Error('500'))
    await waitFor(() => expect(room.textContent).toContain('Daily spend could not be loaded'))
    expect(room.isConnected).toBe(true)
    expect(room.getAttribute('aria-busy')).toBe('false')
  })
})

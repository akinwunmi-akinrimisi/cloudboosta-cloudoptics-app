import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, RouterProvider } from '@tanstack/react-router'
import { act, cleanup, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import problem from '../api/__fixtures__/connection.check_unavailable.json'
import { DemoApi } from '../api/demo'
import type { Connection } from '../api/types'
import { ApiError } from '../api/types'
import { ApiProvider } from '../app/context'
import { createAppRouter } from '../app/router'

// 3a-HOLD-3b. With queued jobs (staging, production) "Check again" answers 202 and the web polls
// until the connection leaves "validating". A check that could not run (AWS gave no answer about
// the customer's role, ADR-029 §8) stores nothing: the status comes back and the time of the last
// check is the one the page had when the button was pressed. The page then says so, in the words
// of the API's 503 (src/api/__fixtures__/connection.check_unavailable.json), in a status region
// that is on the page before the words are (WCAG 2.2 SC 4.1.3, technique ARIA22).
//
// Onboarding's Check access used to spin on "Checking access" with no way out while a new
// connection stayed pending: after STILL_WAITING_MS it says it is still waiting for an answer
// (every cloud's connect flow ends there), offers "Check again" and asks every 15 s instead of
// every 3 s, until the connection resolves.

const COULDNT = problem.title
const STILL_WAITING = 'Still waiting for an answer.'

async function workspace(validate = true) {
  const api = new DemoApi(0)
  await api.signIn('ngozi@example.com')
  const tenant = await api.createTenant({ name: 'Abuja Analytics', countryCode: 'NG' })
  const setup = await api.createConnection(tenant.id, {
    awsAccountId: '210987654321',
    accountType: 'standalone',
    createCurExport: true,
  })
  if (validate) await api.validateConnection(tenant.id, setup.connection.id)
  const now = async () => (await api.listConnections(tenant.id)).find((c) => c.id === setup.connection.id) as Connection
  return { api, tenantId: tenant.id, id: setup.connection.id, now }
}

function open(api: DemoApi, path: string) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const router = createAppRouter({ api, queryClient }, createMemoryHistory({ initialEntries: [path] }))
  render(
    <ApiProvider api={api}>
      <QueryClientProvider client={queryClient}>
        <RouterProvider router={router} />
      </QueryClientProvider>
    </ApiProvider>,
  )
}

/** The AWS connection's card on the Connections page. */
async function card(): Promise<HTMLElement> {
  const [title] = await screen.findAllByText(
    (_, el) => el?.tagName === 'P' && el.classList.contains('font-medium') && (el.textContent ?? '').startsWith('AWS account'),
  )
  return title?.closest('section') as HTMLElement
}

/** The card's status lines, by their words. */
function said(where: HTMLElement): string[] {
  return within(where)
    .queryAllByRole('status')
    .map((s) => s.textContent ?? '')
}

describe('3a-3 Check again when the check could not run', () => {
  beforeEach(() => {
    localStorage.clear()
    sessionStorage.clear()
  })
  afterEach(() => {
    cleanup()
    vi.useRealTimers()
    vi.restoreAllMocks()
  })

  it('3a-3 Connections: a queued check that came back with nothing stored says it could not check', async () => {
    const { api, tenantId, id, now } = await workspace()
    const before = await now()
    // The poll's last answer: status back to healthy, the last check's time unchanged.
    const validate = vi.spyOn(api, 'validateConnection').mockImplementation(async () => structuredClone(before))
    open(api, '/settings/connections')
    const c = await card()
    // The region is there, empty, before anything is said in it.
    const region = within(c)
      .getAllByRole('status')
      .find((s) => s.textContent === '')
    expect(region).toBeTruthy()
    await userEvent.click(within(c).getByRole('button', { name: 'Check again' }))
    await waitFor(() => expect(region?.textContent).toBe(COULDNT))
    expect(validate).toHaveBeenCalledWith(tenantId, id)

    // A later check stores a result (the queue's retry): the words go once the page sees it.
    validate.mockRestore()
    await api.validateConnection(tenantId, id)
    expect((await now()).lastValidatedAt).not.toBe(before.lastValidatedAt)
    await userEvent.click(screen.getByRole('button', { name: 'Refresh' }))
    await waitFor(() => expect(said(c)).not.toContain(COULDNT))
  })

  it('3a-3 Connections: a check that stored a result, or is still validating, says nothing of the kind', async () => {
    const { api, now } = await workspace()
    const before = await now()
    const answers: Connection[] = [
      { ...before, lastValidatedAt: '2030-01-01T00:00:00Z' },
      { ...before, status: 'validating' },
    ]
    const validate = vi.spyOn(api, 'validateConnection')
    open(api, '/settings/connections')
    const c = await card()
    for (const answer of answers) {
      validate.mockImplementationOnce(async () => structuredClone(answer))
      await userEvent.click(within(c).getByRole('button', { name: 'Check again' }))
      await waitFor(() => expect(validate).toHaveBeenCalledTimes(answers.indexOf(answer) + 1))
      await waitFor(() => expect(within(c).getByRole('button', { name: 'Check again' })).toBeTruthy())
      expect(said(c)).not.toContain(COULDNT)
    }
  })

  it('3a-3 Connections: with inline jobs the 503 shows the same words', async () => {
    const { api } = await workspace()
    vi.spyOn(api, 'validateConnection').mockRejectedValue(new ApiError(503, problem.title, [], problem.code, 60))
    open(api, '/settings/connections')
    const c = await card()
    await userEvent.click(within(c).getByRole('button', { name: 'Check again' }))
    expect((await within(c).findByRole('alert')).textContent).toBe(COULDNT)
  })

  it('3a-3 Check access: Check again appears only after the wait, then polls less and says when it could not check, until it resolves', async () => {
    const { api, tenantId, id, now } = await workspace(false)
    expect((await now()).status).toBe('pending')
    vi.useFakeTimers({ shouldAdvanceTime: true })
    const listed = vi.spyOn(api, 'listConnections')
    const validate = vi.spyOn(api, 'validateConnection').mockImplementation(async () => await now())
    open(api, `/onboarding?check=${id}`)
    expect(await screen.findByRole('heading', { name: 'Checking access' })).toBeTruthy()
    expect(screen.getByText('Testing each permission…')).toBeTruthy()

    // The first minutes: every 3 s, no button.
    await act(() => vi.advanceTimersByTimeAsync(60_000))
    const firstMinute = listed.mock.calls.length
    expect(firstMinute).toBeGreaterThanOrEqual(15)
    await act(() => vi.advanceTimersByTimeAsync(3.5 * 60_000))
    expect(screen.queryByRole('button', { name: 'Check again' })).toBeNull()
    expect(screen.queryByText(STILL_WAITING)).toBeNull()

    // Past the wait: still checking access, a plain line, the button, and a slower poll.
    await act(() => vi.advanceTimersByTimeAsync(40_000))
    expect(screen.getByRole('heading', { name: 'Checking access' })).toBeTruthy()
    expect(screen.getByText(STILL_WAITING)).toBeTruthy()
    const button = screen.getByRole('button', { name: 'Check again' })
    const atWait = listed.mock.calls.length
    await act(() => vi.advanceTimersByTimeAsync(60_000))
    expect(listed.mock.calls.length - atWait).toBeLessThanOrEqual(5)
    expect(listed.mock.calls.length - atWait).toBeGreaterThanOrEqual(3)

    // Check again: the same call as before; nothing was stored, so the page says so.
    const region = screen.getAllByRole('status').find((s) => s.textContent === '')
    expect(region).toBeTruthy()
    await userEvent.setup({ advanceTimers: vi.advanceTimersByTime }).click(button)
    expect(validate).toHaveBeenCalledWith(tenantId, id)
    await waitFor(() => expect(region?.textContent).toBe(COULDNT))

    // The queue's check stores a result: the words go, the page says where to go next, and
    // the poll stops.
    validate.mockRestore()
    await api.validateConnection(tenantId, id)
    expect((await now()).status).toBe('healthy')
    await act(() => vi.advanceTimersByTimeAsync(20_000))
    expect(screen.queryByText(STILL_WAITING)).toBeNull()
    expect(region?.textContent).toBe('')
    const settled = listed.mock.calls.length
    await act(() => vi.advanceTimersByTimeAsync(10 * 60_000))
    expect(listed.mock.calls.length).toBe(settled)
  })
})

import { act, cleanup, screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import type { ConnectionGroups } from '../../api/costmap'
import { ApiError } from '../../api/types'
import { POLL_MS } from './GroupList'
import { listFor, open, workspace } from './testing'

// ADR-023 screen 2 under the Applications page: sections in order, the build's state, restore.

beforeEach(() => {
  localStorage.clear()
  sessionStorage.clear()
})
afterEach(() => {
  cleanup()
  vi.useRealTimers()
  vi.restoreAllMocks()
})

describe('Applications: groups', () => {
  it('lists sections in order with counts', async () => {
    const { api, connectionId } = await workspace('admin')
    const list = vi.spyOn(api, 'listApplications').mockResolvedValue(listFor(connectionId))
    open(api, '/applications')
    const review = await screen.findByRole('list', { name: 'Groups to review' })
    expect(list).toHaveBeenCalledWith(expect.any(String), { rejected: true })
    const headings = screen.getAllByRole('heading', { level: 3 }).map((h) => h.textContent)
    const order = ['To review', 'Applications', 'Shared', 'Not in an application']
    expect(headings.filter((h) => order.some((o) => h?.startsWith(o)))).toEqual([
      expect.stringMatching(/^To review4 to review$/),
      'Applications',
      'Shared',
      'Not in an application',
    ])
    expect(within(review).getAllByRole('listitem')).toHaveLength(4)
    const confirmed = screen.getByRole('list', { name: 'Confirmed applications' })
    expect(within(confirmed).getByRole('link', { name: 'web' })).toBeTruthy()
    const shared = screen.getByRole('list', { name: 'Shared groups' })
    expect(within(shared).getByText(/Shared/)).toBeTruthy()
    expect(within(shared).queryByRole('button')).toBeNull()
    expect(screen.getByText('7 resources in account 111122223333, us-east-1')).toBeTruthy()
    // Rejected last, folded away.
    const rejected = screen.getByRole('button', { name: 'Rejected (1)' })
    expect(rejected.getAttribute('aria-expanded')).toBe('false')
    expect(screen.queryByRole('list', { name: 'Rejected groups' })).toBeNull()
  })

  it('pending build shows the waiting line and polls', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    const { api, connectionId } = await workspace('member')
    const ready = listFor(connectionId)
    const pending: ConnectionGroups[] = [{ ...ready[0]!, build: { state: 'pending', builtAt: null }, groups: [] }]
    const list = vi.spyOn(api, 'listApplications').mockResolvedValueOnce(pending).mockResolvedValue(ready)
    open(api, '/applications')
    expect(await screen.findByText("Grouping your resources. This page updates when it's ready.")).toBeTruthy()
    await act(async () => {
      await vi.advanceTimersByTimeAsync(POLL_MS + 100)
    })
    await waitFor(() => expect(list).toHaveBeenCalledTimes(2))
    expect(await screen.findByRole('list', { name: 'Groups to review' })).toBeTruthy()
    expect(screen.queryByText(/Grouping your resources/)).toBeNull()
  })

  it('says when grouping is out of date', async () => {
    const { api, connectionId } = await workspace('viewer')
    const [entry] = listFor(connectionId)
    vi.spyOn(api, 'listApplications').mockResolvedValue([{ ...entry!, build: { state: 'stale', builtAt: null } }])
    open(api, '/applications')
    expect(await screen.findByText('Grouping is out of date; we retry every hour.')).toBeTruthy()
  })

  it('restore from rejected', async () => {
    const { api, tenantId, connectionId } = await workspace('member')
    const list = listFor(connectionId)
    vi.spyOn(api, 'listApplications').mockResolvedValue(list)
    const batch = list[0]!.groups.find((g) => g.name === 'batch')!
    const decide = vi.spyOn(api, 'decideApplication').mockResolvedValue({} as never)
    const { user } = open(api, '/applications')
    await user.click(await screen.findByRole('button', { name: 'Rejected (1)' }))
    await user.click(screen.getByRole('button', { name: 'Restore batch' }))
    expect(decide).toHaveBeenCalledWith(tenantId, batch.id, 'restore', batch.version)
  })

  it('a refused restore shows the reason with Reload and reloads the list', async () => {
    const { api, connectionId } = await workspace('member')
    const list = vi.spyOn(api, 'listApplications').mockResolvedValue(listFor(connectionId))
    vi.spyOn(api, 'decideApplication').mockRejectedValue(
      new ApiError(409, 'This group changed. Reload to see the latest.'),
    )
    const { user } = open(api, '/applications')
    await user.click(await screen.findByRole('button', { name: 'Rejected (1)' }))
    const before = list.mock.calls.length
    await user.click(screen.getByRole('button', { name: 'Restore batch' }))
    const alert = await screen.findByRole('alert')
    expect(alert.textContent).toContain('This group changed. Reload to see the latest.')
    // A space before the button, not only a margin: the alert is read as one text.
    expect(alert.textContent).toMatch(/\S Reload$/)
    await waitFor(() => expect(list.mock.calls.length).toBeGreaterThan(before))
    await user.click(within(alert).getByRole('button', { name: 'Reload' }))
    await waitFor(() => expect(screen.queryByRole('alert')).toBeNull())
  })

  it('viewer sees no restore button', async () => {
    const { api, connectionId } = await workspace('viewer')
    vi.spyOn(api, 'listApplications').mockResolvedValue(listFor(connectionId))
    const { user } = open(api, '/applications')
    await user.click(await screen.findByRole('button', { name: 'Rejected (1)' }))
    expect(screen.getByRole('list', { name: 'Rejected groups' })).toBeTruthy()
    expect(screen.queryByRole('button', { name: /Restore/ })).toBeNull()
  })
})

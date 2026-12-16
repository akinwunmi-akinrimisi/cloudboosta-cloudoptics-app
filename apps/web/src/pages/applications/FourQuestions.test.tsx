import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, describe, expect, it, vi } from 'vitest'

import type { GroupAnswers } from '../../api/costmap'
import { DemoApi } from '../../api/demo'
import { ApiError } from '../../api/types'
import { ApiProvider } from '../../app/context'
import { FourQuestions } from './FourQuestions'
import { detailFor, open, workspace } from './testing'

// ADR-023 screen 4: the four questions per confirmed application, stored and editable.

const STORED: GroupAnswers = {
  live: 'internal',
  downtime: 'day',
  sensitivity: 'payment_or_health',
  busiest: 'business_hours',
  busiestTz: 'Africa/Lagos',
  complete: true,
  answeredAt: '2026-12-16T09:00:00Z',
}

function mount(props: { answers: GroupAnswers | null; canWrite: boolean; onReload?: () => void }) {
  const api = new DemoApi(0)
  const save = vi.spyOn(api, 'saveAnswers').mockImplementation(async (_t, _g, body) => ({
    live: body.live ?? null,
    downtime: body.downtime ?? null,
    sensitivity: body.sensitivity ?? null,
    busiest: body.busiest ?? null,
    busiestTz: body.busiestTz ?? null,
    complete: true,
    answeredAt: '2026-12-16T10:00:00Z',
  }))
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const { container } = render(
    <ApiProvider api={api}>
      <QueryClientProvider client={client}>
        <FourQuestions tenantId="t1" groupId="g1" {...props} />
      </QueryClientProvider>
    </ApiProvider>,
  )
  return { save, user: userEvent.setup(), container }
}

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

describe('Four questions', () => {
  it('renders four fieldsets with legends', () => {
    mount({ answers: null, canWrite: true })
    const groups = screen.getAllByRole('group')
    expect(groups.map((g) => g.querySelector('legend')?.textContent)).toEqual([
      'Is it live?',
      'How long can it be down?',
      'How sensitive is its data?',
      'When is it busiest?',
    ])
    for (const g of groups) expect(within(g).getByText(/^Why we ask:/)).toBeTruthy()
    const live = screen.getByRole('group', { name: 'Is it live?' })
    expect(within(live).getAllByRole('radio').map((r) => r.closest('label')!.textContent)).toEqual([
      'Live',
      'Not launched yet',
      'Internal only',
      'Not used',
    ])
    const sensitive = screen.getByRole('group', { name: 'How sensitive is its data?' })
    expect(within(sensitive).getByRole('radio', { name: 'Payment or health' })).toBeTruthy()
  })

  it('time zone appears only for business hours', async () => {
    const { user } = mount({ answers: null, canWrite: true })
    expect(screen.queryByLabelText('Time zone')).toBeNull()
    await user.click(screen.getByRole('radio', { name: 'Business hours' }))
    const zone = screen.getByLabelText('Time zone') as HTMLSelectElement
    expect(zone.value).toBe(Intl.DateTimeFormat().resolvedOptions().timeZone)
    await user.click(screen.getByRole('radio', { name: 'Evenings' }))
    expect(screen.queryByLabelText('Time zone')).toBeNull()
  })

  it('save sends only the four enums and tz', async () => {
    const { save, user } = mount({ answers: null, canWrite: true })
    await user.click(screen.getByRole('radio', { name: 'Live' }))
    await user.click(screen.getByRole('radio', { name: 'Minutes' }))
    await user.click(screen.getByRole('radio', { name: 'Business hours' }))
    await user.selectOptions(screen.getByLabelText('Time zone'), 'Europe/London')
    await user.click(screen.getByRole('button', { name: 'Save answers' }))
    expect(save).toHaveBeenCalledWith('t1', 'g1', {
      live: 'live',
      downtime: 'minutes',
      sensitivity: null,
      busiest: 'business_hours',
      busiestTz: 'Europe/London',
      answeredAt: null,
    })
    expect(await screen.findByText('Saved')).toBeTruthy()
    expect(screen.getByText('Saved').closest('[aria-live]')).toBeTruthy()
    await user.click(screen.getByRole('radio', { name: "Don't know" }))
    await user.click(screen.getByRole('button', { name: 'Save answers' }))
    // The second save says which answers it replaces: the ones it just saved.
    expect(save.mock.calls[1]![2]).toEqual({
      live: 'live',
      downtime: 'minutes',
      sensitivity: null,
      busiest: 'unknown',
      answeredAt: '2026-12-16T10:00:00Z',
    })
  })

  it('sends the answeredAt it loaded, and offers Reload when someone saved first', async () => {
    const onReload = vi.fn()
    const { save, user } = mount({ answers: STORED, canWrite: true, onReload })
    save.mockRejectedValueOnce(new ApiError(409, 'These answers changed. Reload to see the latest.'))
    await user.click(screen.getByRole('radio', { name: 'Live' }))
    await user.click(screen.getByRole('button', { name: 'Save answers' }))
    expect(save.mock.calls[0]![2].answeredAt).toBe(STORED.answeredAt)
    expect(await screen.findByText('These answers changed. Reload to see the latest.')).toBeTruthy()
    await user.click(screen.getByRole('button', { name: 'Reload' }))
    expect(onReload).toHaveBeenCalledOnce()
  })

  it('says plainly when the group is gone (404), with no Reload', async () => {
    const { save, user } = mount({ answers: null, canWrite: true, onReload: vi.fn() })
    save.mockRejectedValueOnce(new ApiError(404, 'Group not found'))
    await user.click(screen.getByRole('button', { name: 'Save answers' }))
    expect(await screen.findByText(/could not find this group any more/)).toBeTruthy()
    expect(screen.queryByRole('button', { name: 'Reload' })).toBeNull()
  })

  it('edit later shows stored answers', () => {
    mount({ answers: STORED, canWrite: true })
    expect((screen.getByRole('radio', { name: 'Internal only' }) as HTMLInputElement).checked).toBe(true)
    expect((screen.getByRole('radio', { name: 'A day' }) as HTMLInputElement).checked).toBe(true)
    expect((screen.getByRole('radio', { name: 'Payment or health' }) as HTMLInputElement).checked).toBe(true)
    expect((screen.getByLabelText('Time zone') as HTMLSelectElement).value).toBe('Africa/Lagos')
  })

  it('viewer sees read-only answers', () => {
    mount({ answers: { ...STORED, downtime: null, complete: false }, canWrite: false })
    expect(screen.queryByRole('radio')).toBeNull()
    expect(screen.queryByRole('button')).toBeNull()
    const list = screen.getByRole('list', { name: 'The four questions' })
    expect(within(list).getByText('Internal only')).toBeTruthy()
    expect(within(list).getByText('Not answered yet')).toBeTruthy()
    expect(within(list).getByText('Business hours (Africa/Lagos)')).toBeTruthy()
  })

  it('works at 320px without horizontal scroll', () => {
    const { container } = mount({ answers: null, canWrite: true })
    const grid = container.querySelector('[data-testid="four-questions-grid"]')!
    expect(grid.className).toContain('grid-cols-1')
    expect(grid.className).toMatch(/sm:grid-cols-2/)
    for (const label of container.querySelectorAll('label')) {
      expect(label.className).not.toMatch(/whitespace-nowrap|w-\[/)
    }
  })

  it('shows on the review screen for a confirmed group', async () => {
    const ws = await workspace('member')
    const g = detailFor(ws.connectionId)
    vi.spyOn(ws.api, 'listApplications').mockResolvedValue([])
    vi.spyOn(ws.api, 'getApplication').mockResolvedValue(g)
    open(ws.api, `/applications/${g.id}`)
    const section = await screen.findByRole('region', { name: 'The four questions' })
    expect(section.id).toBe('four-questions')
    expect((within(section).getByRole('radio', { name: 'Live' }) as HTMLInputElement).checked).toBe(true)
  })
})

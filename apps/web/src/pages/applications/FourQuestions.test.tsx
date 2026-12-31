import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, describe, expect, it, vi } from 'vitest'

import type { GroupAnswers } from '../../api/costmap'
import type { GroupAnswersDeploy } from '../../api/deploy'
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

function mount(props: { answers: GroupAnswers | null; canWrite: boolean; onReload?: () => void; deploy?: boolean }) {
  const api = new DemoApi(0)
  const save = vi.spyOn(api, 'saveAnswers').mockImplementation(async (_t, _g, body) => ({
    live: body.live ?? null,
    downtime: body.downtime ?? null,
    sensitivity: body.sensitivity ?? null,
    busiest: body.busiest ?? null,
    busiestTz: body.busiestTz ?? null,
    complete: true,
    answeredAt: '2026-12-16T10:00:00Z',
    ...(body.replaceable !== undefined || body.firstRequestDelay !== undefined
      ? { replaceable: body.replaceable ?? null, firstRequestDelay: body.firstRequestDelay ?? null }
      : {}),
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
    // A space before the button, not only a margin: the alert is read as one text.
    expect(screen.getByRole('alert').textContent).toMatch(/\S Reload$/)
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

  it('questions 5 and 6 are optional and save', async () => {
    const { save, user } = mount({ answers: STORED, canWrite: true, deploy: true })
    const q5 = screen.getByRole('group', { name: 'Can any running copy of this app be replaced at any moment without losing data?' })
    const q6 = screen.getByRole('group', { name: 'Can users wait about a second on the first request after a quiet spell?' })
    expect(within(q5).getByText(/^Why we ask: Whether a server keeps data on its own disk or in memory/)).toBeTruthy()
    expect(within(q6).getByText(/^Why we ask: Some ways of running an app take up to a second/)).toBeTruthy()
    expect(within(q5).getAllByRole('radio').map((r) => r.closest('label')!.textContent)).toEqual(['Yes', 'No', "Don't know"])
    expect(screen.getByText('Moves that replace servers need question 5.')).toBeTruthy()
    // Optional: saving with neither answered sends nulls and the four answers keep working.
    await user.click(screen.getByRole('button', { name: 'Save answers' }))
    expect(save.mock.calls[0]![2]).toMatchObject({ replaceable: null, firstRequestDelay: null, live: 'internal' })
    await user.click(within(q5).getByRole('radio', { name: 'Yes' }))
    await user.click(within(q6).getByRole('radio', { name: "Don't know" }))
    await user.click(screen.getByRole('button', { name: 'Save answers' }))
    expect(save.mock.calls[1]![2]).toMatchObject({ replaceable: 'yes', firstRequestDelay: 'dont_know' })
    expect(await screen.findAllByText('Saved')).toBeTruthy()
  })

  it('an answered question 5 or 6 can be cleared back to unanswered (M7)', async () => {
    const { save, user } = mount({ answers: { ...STORED, replaceable: 'yes', firstRequestDelay: 'no' } as GroupAnswersDeploy, canWrite: true, deploy: true })
    const q5 = screen.getByRole('group', { name: 'Can any running copy of this app be replaced at any moment without losing data?' })
    const q6 = screen.getByRole('group', { name: 'Can users wait about a second on the first request after a quiet spell?' })
    expect((within(q5).getByRole('radio', { name: 'Yes' }) as HTMLInputElement).checked).toBe(true)
    // WCAG 2.5.3: the name starts with the visible text.
    await user.click(within(q5).getByRole('button', { name: 'Clear answer to question 5' }))
    expect((within(q5).getByRole('radio', { name: 'Yes' }) as HTMLInputElement).checked).toBe(false)
    expect(document.activeElement).toBe(within(q5).getByRole('radio', { name: 'Yes' }))
    // Nothing to clear once it is clear.
    expect(within(q5).queryByRole('button', { name: /Clear answer/ })).toBeNull()
    expect(within(q6).getByRole('button', { name: 'Clear answer to question 6' })).toBeTruthy()
    await user.click(screen.getByRole('button', { name: 'Save answers' }))
    expect(save.mock.calls[0]![2]).toMatchObject({ replaceable: null, firstRequestDelay: 'no' })
  })

  it('without deployment advice the two questions are not there and are never sent', async () => {
    const { save, user } = mount({ answers: STORED, canWrite: true })
    expect(screen.getAllByRole('group')).toHaveLength(4)
    expect(screen.queryByText('Moves that replace servers need question 5.')).toBeNull()
    await user.click(screen.getByRole('button', { name: 'Save answers' }))
    expect('replaceable' in save.mock.calls[0]![2]).toBe(false)
    expect('firstRequestDelay' in save.mock.calls[0]![2]).toBe(false)
  })

  it('409 shows the someone-saved-since message', async () => {
    const onReload = vi.fn()
    const { save, user } = mount({ answers: STORED, canWrite: true, deploy: true, onReload })
    save.mockRejectedValueOnce(new ApiError(409, 'These answers changed. Reload to see the latest.'))
    await user.click(within(screen.getByRole('group', { name: /replaced at any moment/ })).getByRole('radio', { name: 'Yes' }))
    await user.click(screen.getByRole('button', { name: 'Save answers' }))
    expect(await screen.findByText('These answers changed. Reload to see the latest.')).toBeTruthy()
    expect(save.mock.calls[0]![2].answeredAt).toBe(STORED.answeredAt)
    await user.click(screen.getByRole('button', { name: 'Reload' }))
    expect(onReload).toHaveBeenCalledOnce()
  })

  it('viewers read the two answers, in words', () => {
    mount({ answers: { ...STORED, replaceable: 'no', firstRequestDelay: null } as GroupAnswers, canWrite: false, deploy: true })
    const list = screen.getByRole('list', { name: 'The four questions' })
    expect(within(list).getByText('Can any running copy of this app be replaced at any moment without losing data?')).toBeTruthy()
    expect(within(list).getByText('No')).toBeTruthy()
    expect(within(list).getAllByText('Not answered yet').length).toBeGreaterThan(0)
  })

  // The review screen decides: deployAdvice on AND the answers payload has both keys (review I1, I2).
  async function review(opts: { advice: boolean; keys: boolean; profile: 'ok' | 'fails' | 'never' }) {
    localStorage.clear()
    const ws = await workspace('member')
    const t = await ws.api.getTenant(ws.tenantId)
    vi.spyOn(ws.api, 'getTenant').mockResolvedValue({ ...t, deployAdvice: opts.advice })
    const g = detailFor(ws.connectionId)
    const answers = { ...g.answers!, ...(opts.keys ? { replaceable: 'yes', firstRequestDelay: null } : {}) }
    vi.spyOn(ws.api, 'listApplications').mockResolvedValue([])
    vi.spyOn(ws.api, 'getApplication').mockResolvedValue({ ...g, answers })
    const profile = vi.spyOn(ws.api, 'getProfile')
    if (opts.profile === 'fails') profile.mockRejectedValue(new ApiError(500, 'Request failed (500)'))
    else if (opts.profile === 'never') profile.mockReturnValue(new Promise(() => {}))
    else profile.mockResolvedValue({ workloads: [], cloudwatch: { monthUsd: null, metricsThisMonth: 0, capMetrics: 0, paused: false } })
    const save = vi.spyOn(ws.api, 'saveAnswers').mockImplementation(async (_t, _g, body) => ({ ...answers, ...body, answeredAt: '2026-12-21T10:00:00Z' }) as GroupAnswers)
    const o = open(ws.api, `/applications/${g.id}`)
    const section = await screen.findByRole('region', { name: 'The four questions' })
    return { section, save, user: o.user }
  }

  it('(a) deployAdvice on but the API has no Q5/Q6 keys: not shown, not sent', async () => {
    const { section, save, user } = await review({ advice: true, keys: false, profile: 'ok' })
    expect(within(section).queryByText('Moves that replace servers need question 5.')).toBeNull()
    await user.click(within(section).getByRole('button', { name: 'Save answers' }))
    expect('replaceable' in save.mock.calls[0]![2]).toBe(false)
    expect('firstRequestDelay' in save.mock.calls[0]![2]).toBe(false)
  })

  it('(b) the profile loading or failing does not drop existing Q5/Q6 answers', async () => {
    for (const profile of ['fails', 'never'] as const) {
      cleanup()
      const { section, save, user } = await review({ advice: true, keys: true, profile })
      expect(await within(section).findByText('Moves that replace servers need question 5.')).toBeTruthy()
      await user.click(within(section).getByRole('button', { name: 'Save answers' }))
      expect(save.mock.calls[0]![2]).toMatchObject({ replaceable: 'yes', firstRequestDelay: null })
    }
  })

  it('deployAdvice off: not shown and not sent, even if the keys are there', async () => {
    const { section, save, user } = await review({ advice: false, keys: true, profile: 'ok' })
    expect(within(section).queryByText('Moves that replace servers need question 5.')).toBeNull()
    await user.click(within(section).getByRole('button', { name: 'Save answers' }))
    expect('replaceable' in save.mock.calls[0]![2]).toBe(false)
  })
})

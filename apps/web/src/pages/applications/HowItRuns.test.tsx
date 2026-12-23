import { cleanup, screen, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import fixture from '../../api/__fixtures__/deploy.profile.json'
import type { ProfileView } from '../../api/deploy'
import { ApiError } from '../../api/types'
import { detailFor, open, workspace } from './testing'

const CAPTURE = fixture as unknown as ProfileView
const WEEKLY = Array.from({ length: 168 }, (_, i) => {
  const hour = i % 24
  const day = Math.floor(i / 24)
  return Math.round((0.4 + (hour >= 9 && hour <= 17 ? 1.4 : 0) - (day >= 5 ? 0.2 : 0)) * 100) / 100
})

function profile(over: Partial<ProfileView['workloads'][number]> = {}, cloudwatch: Partial<ProfileView['cloudwatch']> = {}): ProfileView {
  const w = CAPTURE.workloads[0]!
  return {
    workloads: [{ ...w, features: { ...w.features, weekly: WEEKLY }, scaling: [{ label: 'Servers (minimum / maximum)', value: '4 / 12' }], ...over }],
    cloudwatch: { ...CAPTURE.cloudwatch, ...cloudwatch },
  }
}

async function mount(view: ProfileView | ApiError, role: 'admin' | 'member' | 'viewer' = 'member', advice = true) {
  const ws = await workspace(role)
  const t = await ws.api.getTenant(ws.tenantId)
  vi.spyOn(ws.api, 'getTenant').mockResolvedValue({ ...t, deployAdvice: advice })
  const g = detailFor(ws.connectionId)
  vi.spyOn(ws.api, 'listApplications').mockResolvedValue([])
  vi.spyOn(ws.api, 'getApplication').mockResolvedValue(g)
  if (view instanceof ApiError) vi.spyOn(ws.api, 'getProfile').mockRejectedValue(view)
  else vi.spyOn(ws.api, 'getProfile').mockResolvedValue(view)
  vi.spyOn(ws.api, 'getMoves').mockRejectedValue(new ApiError(404, 'Not available'))
  const o = open(ws.api, `/applications/${g.id}`)
  return { ...ws, ...o }
}

beforeEach(() => localStorage.clear())
afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

const panel = () => screen.findByRole('region', { name: 'How it runs' })

describe('How it runs', () => {
  it('heat grid has a table alternative with every hour', async () => {
    await mount(profile())
    const region = await panel()
    const picture = within(region).getByRole('img', { name: /Weekly shape of the traffic\. Busiest: Monday 09:00\. Quietest: Saturday 00:00/ })
    expect(picture).toBeTruthy()
    const table = within(region).getByRole('table', { name: 'Traffic by day and hour, as a share of its average' })
    expect(within(table).getAllByRole('columnheader')).toHaveLength(25) // the corner + 24 hours
    expect(within(table).getAllByRole('rowheader')).toHaveLength(7)
    expect(within(table).getAllByRole('cell')).toHaveLength(168)
    expect(within(table).getByRole('rowheader', { name: 'Sunday' })).toBeTruthy()
  })

  it('the visible drawing has day and hour axis labels (M5)', async () => {
    await mount(profile())
    const axes = within(await panel()).getByTestId('heat-axes')
    for (const d of ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun']) expect(within(axes).getByText(d)).toBeTruthy()
    for (const h of ['00', '06', '12', '18']) expect(within(axes).getByText(h)).toBeTruthy()
    expect(within(axes).getByText('Hour of the day')).toBeTruthy()
    // The drawing itself keeps one description; the axes are not read twice.
    expect(within(axes).getByRole('img').getAttribute('aria-label')).toMatch(/^Weekly shape/)
    expect(axes.querySelector('[aria-hidden="true"]')).toBeTruthy()
  })

  it('no colour-only meaning: every cell of the drawing is also text in the table', async () => {
    await mount(profile())
    const table = within(await panel()).getByRole('table')
    const cells = within(table).getAllByRole('cell').map((c) => c.textContent)
    expect(cells[9]).toBe('180%') // Monday 09:00
    expect(cells[0]).toBe('40%')
    expect(cells.every((t) => /^\d+%$/.test(t ?? ''))).toBe(true)
    expect(within(await panel()).getByText(/Darker means busier/)).toBeTruthy()
  })

  it('says how busy it gets, in words', async () => {
    await mount(profile())
    const region = await panel()
    expect(within(region).getByText(/busy about a third of the time/)).toBeTruthy()
    // Typical and busiest minute, in the figures list (the heat table's hour headers also say 10).
    expect(within(region).getAllByText('10').some((e) => e.tagName === 'DD')).toBe(true)
    expect(within(region).getAllByText('100').some((e) => e.tagName === 'DD')).toBe(true)
    expect(within(region).getByText('4 / 12')).toBeTruthy()
    expect(within(region).getAllByText(/21 Dec 2026/).length).toBe(3)
    expect(within(region).getByText(/\$0\.00029/)).toBeTruthy()
  })

  it("couldn't-check lines and how to fix them", async () => {
    // The capture's line (memory needs the CloudWatch agent) has no fix; the fix link below uses
    // a hand-made line, as no Task 8 reason carries one.
    const captured = CAPTURE.workloads[0]!.couldntCheck
    const scaling = { key: 'scaling_template_too_old', item: 'Scaling settings', detail: 'Cloudoptics access is older than 2.3.0.', fix: 'update_access' as const }
    await mount(profile({ couldntCheck: [...captured, scaling] }))
    const region = await panel()
    const list = within(region).getByRole('list', { name: "What we couldn't check" })
    expect(within(list).getByText('Memory use')).toBeTruthy()
    expect(within(list).getByText('Scaling settings')).toBeTruthy()
    const fix = within(list).getByRole('link', { name: 'Update Cloudoptics access to 2.3.0' })
    expect(fix.getAttribute('href')).toBe('/settings/connections')
  })

  it('not enough history below 28 days', async () => {
    await mount(profile({ historyDays: 19 }))
    expect(within(await panel()).getByText(/Not enough history yet/)).toBeTruthy()
  })

  it('paused state shown', async () => {
    await mount(profile({}, { paused: true }))
    const region = await panel()
    expect(within(region).getByText("Paused: this month's CloudWatch read limit is reached")).toBeTruthy()
  })

  it('over the profiling limit says so', async () => {
    await mount(profile({ overLimit: true }))
    expect(within(await panel()).getByText(/over the profiling limit/)).toBeTruthy()
  })

  it('shows nothing, and no error, when the workspace has no deployment advice', async () => {
    await mount(new ApiError(404, 'Not available for this workspace.'))
    await screen.findByRole('heading', { level: 1 })
    await vi.waitFor(() => expect(screen.queryByText('Loading…')).toBeNull())
    expect(screen.queryByRole('region', { name: 'How it runs' })).toBeNull()
    expect(screen.queryByRole('alert')).toBeNull()
  })

  it('offers the opt-in entry to the people who can read it', async () => {
    vi.spyOn(Object.getPrototypeOf(new (await import('../../api/demo')).DemoApi(0)), 'getCloudWatch').mockResolvedValue({
      accepted: false, acceptedAt: null, firstBuildMetrics: 1, monthlyMetrics: 1, capMetrics: 1, ratePer1000Usd: '0.01', firstBuildUsd: '0.01', monthUsd: '0.01', priceDate: '2026-12-11', couldntPrice: null,
    })
    await mount(profile(), 'admin')
    expect(await within(await panel()).findByRole('button', { name: 'Turn on traffic reading' })).toBeTruthy()
  })

  it('is not asked, and shows nothing, when the workspace has no deployment advice (deployAdvice off)', async () => {
    const ws = await mount(profile(), 'admin', false)
    await screen.findByRole('heading', { level: 1 })
    await vi.waitFor(() => expect(screen.queryByText('Loading…')).toBeNull())
    expect(screen.queryByRole('region', { name: 'How it runs' })).toBeNull()
    expect(ws.api.getProfile).not.toHaveBeenCalled()
  })

  it('a server error is an error, not "off"', async () => {
    await mount(new ApiError(500, 'Request failed (500)'))
    const alert = await screen.findByRole('alert')
    expect(alert.textContent).toContain('Something went wrong. Try again.')
  })
})

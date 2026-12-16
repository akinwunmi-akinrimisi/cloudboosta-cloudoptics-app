import { cleanup, screen, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { costsFor, GROUP, listFor, open, workspace } from './testing'

// ADR-023 screen 2, cost per application (stage 3 Task 9): each application's cost for the
// period, the "where the money goes" summary that adds up to the total, the period and its
// difference from the Overview, the currency, and the states.

beforeEach(() => {
  localStorage.clear()
  sessionStorage.clear()
})
afterEach(() => {
  cleanup()
  vi.useRealTimers()
  vi.restoreAllMocks()
})

async function setUp(over: Parameters<typeof costsFor>[1] = {}, view: 'usd' | 'local' | 'both' = 'usd') {
  const w = await workspace('member')
  vi.spyOn(w.api, 'listApplications').mockResolvedValue(listFor(w.connectionId))
  const costs = vi.spyOn(w.api, 'listMapCosts').mockResolvedValue(costsFor(w.connectionId, over))
  const me = await w.api.me()
  vi.spyOn(w.api, 'me').mockResolvedValue({ ...me, preferredCurrencyView: view })
  return { ...w, costs }
}

const summary = () => screen.findByRole('region', { name: /^Where the money goes for / })

/** Minor units shown in a row, per currency ("$10.01 · ₦16,129.30", "-$5.00", "≈-₦8.06"). */
function amounts(text: string) {
  const out = { usd: 0, local: 0 }
  for (const m of text.matchAll(/≈?(-)?([$₦])([\d,]+)\.(\d{2})/g)) {
    const minor = Number(m[3]!.replaceAll(',', '')) * 100 + Number(m[4])
    out[m[2] === '$' ? 'usd' : 'local'] += m[1] ? -minor : minor
  }
  return out
}

/** The summed parts (every row but the header and the total) and the total, as displayed. */
function displayed(rows: HTMLElement[]) {
  const body = rows.slice(1, -1).map((r) => amounts(r.textContent ?? ''))
  const parts = body.reduce((a, b) => ({ usd: a.usd + b.usd, local: a.local + b.local }), { usd: 0, local: 0 })
  return [parts, amounts(rows.at(-1)!.textContent ?? '')] as const
}

describe('Applications: costs', () => {
  it('shows cost per application and shared part', async () => {
    const w = await setUp()
    open(w.api, '/applications')
    const confirmed = await screen.findByRole('list', { name: 'Confirmed applications' })
    const web = within(confirmed).getByRole('link', { name: 'web' }).closest('li')!
    expect(web.textContent).toContain('$120.00')
    expect(web.textContent).toContain('includes $20.00 shared')
    const shared = screen.getByRole('list', { name: 'Shared groups' })
    expect(shared.textContent).toContain('$15.00')
    // Within a section, the most expensive first.
    const review = screen.getByRole('list', { name: 'Groups to review' })
    const names = within(review)
      .getAllByRole('link')
      .map((a) => a.textContent)
    expect(names).toEqual(['admin-alb', 'shop-dev', 'Database cluster reports-cluster', 'EKS cluster analytics'])
  })

  it('summary lines add to the total', async () => {
    const w = await setUp()
    open(w.api, '/applications')
    const region = await summary()
    const rows = within(region).getAllByRole('row')
    const text = rows.map((r) => r.textContent)
    expect(text[1]).toMatch(/^Applications\$205\.50$/)
    expect(text).toContain('Shared$15.00')
    expect(text).toContain('Not in an application$8.00')
    expect(text).toContain('Data transfer not tied to a resource$4.00')
    expect(text).toContain('Tax$3.00')
    expect(text).toContain('Credits-$5.00')
    expect(text).toContain('Costed but not found on the map$58.00')
    expect(text.at(-1)).toBe('Total for the last 29 complete days$288.50')
    // The displayed parts add up to the displayed total.
    const [parts, total] = displayed(rows)
    expect(parts.usd).toBe(total.usd)
    expect(screen.queryByText("These totals don't add up yet. We're checking.")).toBeNull()
  })

  // Parts that each round up (10.005 + 10.005 + 9.99 = 30.00): rounded one by one they would show
  // 30.01. The total is rounded once and shared out by largest remainder, in every view.
  it.each(['usd', 'local', 'both'] as const)('displayed rows add up to the displayed total (%s)', async (view) => {
    const fx = { currency: 'NGN', rate: '1612.123457', estimated: false, basis: 'manual' }
    const [base] = costsFor('x')
    const w = await setUp(
      {
        fx,
        totalUsd: '30.000000',
        applications: [],
        shared: [{ groupId: GROUP.shared, costUsd: '10.005000' }],
        notInApplicationUsd: '10.005000',
        dataTransferNotTied: [{ accountId: '111122223333', region: 'us-east-1', costUsd: '9.990000' }],
        notTied: [],
        costedNotDiscovered: { ...base!.costedNotDiscovered!, totalUsd: '0.000000', count: 0, top: [] },
      },
      view,
    )
    open(w.api, '/applications')
    const rows = within(await summary()).getAllByRole('row')
    const [parts, total] = displayed(rows)
    if (view !== 'local') expect(total.usd).toBe(3000)
    if (view !== 'usd') expect(total.local).toBe(4836370) // 30 x 1612.123457 = 48,363.70
    expect(parts).toEqual(total)
  })

  it('the not-tied heading names its own group of rows', async () => {
    const w = await setUp()
    open(w.api, '/applications')
    const region = await summary()
    const heading = within(region).getByRole('rowheader', { name: 'Not tied to a resource' })
    expect(heading.getAttribute('scope')).toBe('rowgroup')
    const group = heading.closest('tbody')!
    expect([...group.querySelectorAll('tr')].map((r) => r.textContent)).toEqual([
      'Not tied to a resource',
      'Credits-$5.00',
      'Tax$3.00',
    ])
  })

  it('reconciliation warning when not reconciled', async () => {
    const w = await setUp({ reconciled: false })
    open(w.api, '/applications')
    await summary()
    expect(screen.getByText("These totals don't add up yet. We're checking.")).toBeTruthy()
    // The numbers stay.
    expect(screen.getByText('$288.50')).toBeTruthy()
  })

  it('converts with the period rate in local and both views', async () => {
    const fx = { currency: 'NGN', rate: '1612.5', estimated: true, basis: 'reference' }
    const w = await setUp({ fx }, 'local')
    open(w.api, '/applications')
    const region = await summary()
    expect(within(region).getByText('≈₦465,206.25')).toBeTruthy()
    expect(screen.getByText('Billed in USD; converted at about ≈₦1,612.50 per $ (average of daily rates).')).toBeTruthy()
    cleanup()
    vi.restoreAllMocks()
    localStorage.clear()
    const both = await setUp({ fx }, 'both')
    open(both.api, '/applications')
    expect(within(await summary()).getByText('$288.50 · ≈₦465,206.25')).toBeTruthy()
  })

  it('falls back to USD with note when fxMissing', async () => {
    const w = await setUp({ fx: null, fxMissing: true }, 'local')
    open(w.api, '/applications')
    const region = await summary()
    expect(within(region).getByText('$288.50')).toBeTruthy()
    expect(screen.getByText('No NGN rate for some days; amounts in USD.')).toBeTruthy()
  })

  it('pending keeps old numbers with updating line', async () => {
    const w = await setUp({ state: 'pending' })
    open(w.api, '/applications')
    await summary()
    expect(screen.getByText('Updating costs…')).toBeTruthy()
    expect(screen.getByText('$288.50')).toBeTruthy()
  })

  it('no bills message', async () => {
    const w = await setUp({ state: 'no_bills', snapshotId: null, period: null, totalUsd: null })
    open(w.api, '/applications')
    expect(await screen.findByText('Costs appear after your first bill export arrives.')).toBeTruthy()
    expect(screen.queryByRole('region', { name: /^Where the money goes/ })).toBeNull()
  })

  it('says the period differs from the Overview and marks stale figures', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true, now: new Date('2026-12-16T10:00:00Z') })
    const w = await setUp()
    open(w.api, '/applications')
    await summary()
    expect(screen.getByText(/Last 29 complete days \(1 Nov to 29 Nov 2026\)/)).toBeTruthy()
    expect(screen.getByText(/The Overview shows this month so far, so its figures differ\./)).toBeTruthy()
    // The newest bill day (30 Nov) is weeks old: the bill export has stopped arriving.
    expect(screen.getByText(/No new bill data since 30 Nov 2026\. These figures may be out of date\./)).toBeTruthy()
  })

  it('fresh figures are not marked stale', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true, now: new Date('2026-12-01T10:00:00Z') })
    const w = await setUp()
    open(w.api, '/applications')
    await summary()
    expect(screen.queryByText(/No new bill data since/)).toBeNull()
  })

  it('summary region has unique aria-label', async () => {
    const w = await setUp()
    open(w.api, '/applications')
    const region = await summary()
    expect(region.getAttribute('tabindex')).toBe('0')
    expect(region.className).toContain('overflow-x-auto')
    expect(screen.getAllByRole('region', { name: region.getAttribute('aria-label')! })).toHaveLength(1)
  })

  it('renders in dark mode with token classes only', async () => {
    document.documentElement.dataset.theme = 'dark'
    try {
      const w = await setUp({ reconciled: false, state: 'pending' })
      open(w.api, '/applications')
      const region = await summary()
      const card = region.closest('section')!
      const classes = [...card.querySelectorAll('[class]')].flatMap((e) => e.getAttribute('class')!.split(/\s+/))
      const raw = classes.filter((c) => /^(bg|text|border)-(white|black|gray|slate|zinc|neutral|red|green|blue|amber|yellow)(-|$)/.test(c))
      expect(raw).toEqual([])
      expect(classes.some((c) => c.startsWith('dark:'))).toBe(false)
    } finally {
      delete document.documentElement.dataset.theme
    }
  })

  it('links to the split cost data opt-in while it is offered and not on', async () => {
    const w = await setUp()
    vi.spyOn(w.api, 'getSplitData').mockResolvedValue([
      { connectionId: w.connectionId, offer: true, state: 'off', natTemplateUrl: 'x' },
    ])
    open(w.api, '/applications')
    const link = await screen.findByRole('link', { name: 'Container and NAT gateway costs from AWS (optional)' })
    expect(link.getAttribute('href')).toBe('/applications/split-data')
    cleanup()
    vi.restoreAllMocks()
    localStorage.clear()
    const off = await setUp()
    vi.spyOn(off.api, 'getSplitData').mockResolvedValue([
      { connectionId: off.connectionId, offer: false, state: 'off', natTemplateUrl: 'x' },
    ])
    open(off.api, '/applications')
    await summary()
    expect(screen.queryByRole('link', { name: /Container and NAT gateway costs/ })).toBeNull()
  })

  it('shows a costed-but-not-found list with large ones marked', async () => {
    const w = await setUp()
    open(w.api, '/applications')
    await summary()
    expect(screen.getByText('i-0gone000000000001')).toBeTruthy()
  })
})

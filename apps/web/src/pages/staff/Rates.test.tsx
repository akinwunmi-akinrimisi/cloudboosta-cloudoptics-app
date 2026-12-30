import { cleanup, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import staffRates from '../../api/__fixtures__/fx.staffrates.json'
import { DemoApi } from '../../api/demo'
import { ApiError } from '../../api/types'
import type { StaffRates } from '../../api/rates'
import { RATES } from './rateWords'
import { StaleBadge } from './Rates'
import { STAFF } from './words'
import { staffAt } from './testing'

// The staff Exchange rates page (ADR-010; PRD FR-FX-06 "days since update", FR-FX-07): the API's
// working-day ages and stale flags, one row per currency and basis, laid out as sent.

beforeEach(() => localStorage.clear())
afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

async function mount(answer: StaffRates | Error = staffRates as StaffRates) {
  const spy = vi.spyOn(DemoApi.prototype, 'listStaffRates')
  if (answer instanceof Error) spy.mockRejectedValue(answer)
  else spy.mockResolvedValue(answer)
  const s = await staffAt('/staff/rates')
  await screen.findByRole('heading', { level: 1, name: RATES.title })
  return s
}

const bodyRows = () => within(screen.getByRole('table', { name: RATES.table })).getAllByRole('row').slice(1)

describe('Staff: exchange rates', () => {
  it('FX-STALE the badge says stale or up to date in words, in the warning or good tokens', () => {
    render(<StaleBadge stale />)
    const stale = screen.getByText(RATES.stale)
    expect(stale.className).toContain('bg-warning-soft')
    expect(stale.className).toContain('text-warning-ink')
    cleanup()
    render(<StaleBadge stale={false} />)
    const fresh = screen.getByText(RATES.fresh)
    expect(fresh.className).toContain('bg-good-soft')
    expect(screen.queryByText(RATES.stale)).toBeNull()
  })

  it('FX-STALE the days-since-update column shows the API’s working days, and each row its badge', async () => {
    await mount()
    await screen.findByRole('table', { name: RATES.table })
    const head = within(screen.getByRole('table', { name: RATES.table })).getAllByRole('columnheader')
    expect(head.map((h) => h.textContent)).toEqual([RATES.colCurrency, RATES.colRate, RATES.colDate, RATES.colBasis, RATES.colDays, RATES.colStatus])
    const cells = bodyRows().map((row) => within(row).getAllByRole('cell').map((c) => c.textContent))
    const names = bodyRows().map((row) => within(row).getByRole('rowheader').textContent)
    expect(names).toEqual(['XSL', 'XSM', 'XSM', 'XSN', 'XSO'])
    // XSM's official rate is up to date and its market rate is not: each basis has its own row.
    expect(cells).toEqual([
      ['1,530.25', '4 Jan 2027', RATES.basis.official, '5', RATES.stale],
      ['100.00', '30 Dec 2026', RATES.basis.market, '8', RATES.stale],
      ['100.00', '11 Jan 2027', RATES.basis.official, '0', RATES.fresh],
      ['100.00', '30 Dec 2026', RATES.basis.official, '8', RATES.stale],
      ['100.00', '6 Jan 2027', RATES.basis.official, '3', RATES.fresh],
    ])
    expect(screen.getByText(RATES.staleCount(3))).toBeTruthy()
    expect(screen.getByText(RATES.intro(3, '11 Jan 2027'))).toBeTruthy()
    // Not a workspace page: no audit banner; the staff links name this page.
    expect(screen.queryByText(STAFF.audit)).toBeNull()
    const nav = screen.getByRole('navigation', { name: STAFF.nav })
    expect(within(nav).getByRole('link', { name: STAFF.rates }).getAttribute('aria-current')).toBe('page')
  })

  it('FX-STALE every rate stale, no stale rate, no rate at all, and a refusal', async () => {
    const fresh = staffRates as StaffRates
    // Rates are counted, not currencies: both of XSM's stale rates count.
    await mount({ ...fresh, rates: fresh.rates.map((c) => ({ ...c, stale: true })) })
    expect(await screen.findByText(RATES.staleCount(5))).toBeTruthy()
    cleanup()
    vi.restoreAllMocks()
    await mount({ ...fresh, rates: fresh.rates.map((c) => ({ ...c, stale: false })) })
    expect(await screen.findByText(RATES.staleCount(0))).toBeTruthy()
    expect(screen.queryByText(RATES.stale)).toBeNull()
    cleanup()
    vi.restoreAllMocks()
    await mount({ ...fresh, rates: [], futureOnly: 0 })
    expect(await screen.findByText(RATES.none)).toBeTruthy()
    expect(screen.queryByRole('table')).toBeNull()
    cleanup()
    vi.restoreAllMocks()
    // Only future-dated rates: a line of its own, not "no rate has been set".
    await mount({ ...fresh, rates: [], futureOnly: 2 })
    expect(await screen.findByText(RATES.noneInForce)).toBeTruthy()
    expect(screen.queryByText(RATES.none)).toBeNull()
    expect(screen.queryByRole('table')).toBeNull()
    cleanup()
    vi.restoreAllMocks()
    await mount(new ApiError(401, 'Sign in again with multi-factor authentication.'))
    expect((await screen.findByRole('alert')).textContent).toContain('multi-factor')
  })

  it('FX-STALE the demo answers the page', async () => {
    await staffAt('/staff/rates')
    await screen.findByRole('table', { name: RATES.table })
    expect(bodyRows().length).toBeGreaterThan(5)
    expect(screen.getByText(RATES.staleCount(1))).toBeTruthy()
  })

  it('FX-STALE people who are not staff are sent away', async () => {
    const spy = vi.spyOn(DemoApi.prototype, 'listStaffRates')
    const { router } = await staffAt('/staff/rates', false)
    await waitFor(() => expect(router.state.location.pathname).not.toBe('/staff/rates'))
    expect(screen.queryByRole('heading', { level: 1, name: RATES.title })).toBeNull()
    expect(spy).not.toHaveBeenCalled()
  })
})

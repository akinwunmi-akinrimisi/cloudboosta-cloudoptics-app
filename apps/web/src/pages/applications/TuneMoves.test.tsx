import { cleanup, screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { demoMoves } from '../../api/demoDeploy'
import type { MovesView } from '../../api/deploy'
import { ApiError } from '../../api/types'
import { detailFor, expectThemeColours, open, workspace } from './testing'

// Plan Task 31: "Tune what you have". The data is the Shop sample (M14, M18, M17) until PR 9's
// capture exists.

const SHOP = (): MovesView => demoMoves('shop', () => false, () => false)

async function mount(view: MovesView | ApiError, role: 'admin' | 'member' | 'viewer' = 'member', dayRate = false, advice = true) {
  const ws = await workspace(role)
  const g = detailFor(ws.connectionId)
  vi.spyOn(ws.api, 'listApplications').mockResolvedValue([])
  vi.spyOn(ws.api, 'getApplication').mockResolvedValue(g)
  vi.spyOn(ws.api, 'getProfile').mockRejectedValue(new ApiError(404, 'Not available'))
  if (view instanceof ApiError) vi.spyOn(ws.api, 'getMoves').mockRejectedValue(view)
  else vi.spyOn(ws.api, 'getMoves').mockResolvedValue(view)
  const t = await ws.api.getTenant(ws.tenantId)
  vi.spyOn(ws.api, 'getTenant').mockResolvedValue({
    ...t,
    deployAdvice: advice,
    ...(dayRate ? { engineerDayCost: '400', engineerDayCurrency: 'USD' as const } : {}),
  })
  const done = vi.spyOn(ws.api, 'markDone').mockResolvedValue(undefined)
  const o = open(ws.api, `/applications/${g.id}`)
  return { ...ws, ...o, done }
}

const panel = () => screen.findByRole('region', { name: 'Tune what you have' })

beforeEach(() => localStorage.clear())
afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

describe('Tune what you have', () => {
  it('cards in API order with ranges ordered', async () => {
    await mount(SHOP())
    const region = await panel()
    const cards = within(region).getAllByRole('article')
    expect(cards.map((c) => within(c).getByRole('heading', { level: 3 }).textContent)).toEqual([
      'Scheduled scaling for the daily and weekly shape',
      'Right-size the minimum capacity',
      'Mixed instances with Spot above an On-Demand base',
    ])
    expect(within(cards[0]!).getByText(/likely .*70\.00.*between .*40\.00 and .*95\.00 a month/)).toBeTruthy()
    // The table: low <= likely <= high on every row, and no total row (X17).
    const table = within(region).getByRole('table', { name: /Saving by move/ })
    const rows = within(table).getAllByRole('row').slice(1)
    expect(rows).toHaveLength(2) // M14 and M18; M17 has no saving
    const nums = (row: HTMLElement) =>
      within(row)
        .getAllByRole('cell')
        .map((c) => Number(c.textContent!.replace(/[^0-9.]/g, '').split('·')[0]))
    for (const row of rows) {
      const [lo, mid, hi] = nums(row)
      expect(lo!).toBeLessThanOrEqual(mid!)
      expect(mid!).toBeLessThanOrEqual(hi!)
    }
    expect(within(table).queryByText('All tune moves together')).toBeNull()
    // The total is its own line from the API's total, not a column total.
    const line = within(region).getByTestId('tune-total')
    expect(line.closest('table')).toBeNull()
    expect(line.textContent).toMatch(/All tune moves together: likely \$95\.00, between \$50\.00 and \$130\.00 a month/)
    // Not the sum of the rows' lows (40 + 12 = 52) or highs (95 + 38 = 133).
    expect(line.textContent).not.toContain('52.00')
    expect(line.textContent).not.toContain('133.00')
    expect(region.textContent).not.toMatch(/add up|differ a little/)
  })

  it('moves that are listed or blocked say they are not in "All tune moves together"', async () => {
    const view = SHOP()
    const extra = { ...view.workloads[0]!.moves[1]!, moveId: 'M19', title: 'Graviton for the group', status: 'listed' as const }
    view.workloads[0]!.moves.push(extra)
    await mount(view)
    const region = await panel()
    const cards = within(region).getAllByRole('article')
    const listed = cards.find((c) => within(c).queryByRole('heading', { name: 'Graviton for the group' }))!
    expect(within(listed).getByText('Not included in "All tune moves together".')).toBeTruthy()
    expect(within(cards[0]!).queryByText(/Not included in/)).toBeNull()
    const table = within(region).getByRole('table', { name: /Saving by move/ })
    expect(within(table).getByRole('rowheader', { name: /Graviton for the group/ }).textContent).toContain('not in the total')
  })

  it('both currencies do not overflow: the table scrolls and the text wraps', async () => {
    await mount(SHOP())
    const region = await panel()
    const scroller = within(region).getByRole('region', { name: /Saving by move/ })
    expect(scroller.className).toContain('overflow-x-auto')
    for (const card of within(region).getAllByRole('article')) {
      expect(card.className).toMatch(/min-w-0/)
      expect(card.className).not.toMatch(/whitespace-nowrap/)
    }
    expect(region.querySelectorAll('.whitespace-nowrap').length).toBe(0)
  })

  it('payback hidden without a day rate, with the link', async () => {
    const view = SHOP()
    view.workloads[0]!.moves[0]!.payback = null
    await mount(view)
    const card = (await within(await panel()).findAllByRole('article'))[0]!
    const link = within(card).getByRole('link', { name: "Add your team's day rate to see payback" })
    expect(link.getAttribute('href')).toContain('/settings')
    expect(within(card).queryByText(/pays back/)).toBeNull()
  })

  it('payback shown when the API gives it', async () => {
    await mount(SHOP(), 'member', true)
    const card = (await within(await panel()).findAllByRole('article'))[0]!
    expect(within(card).getByText(/Likely pays back in about 0 months|pays back/)).toBeTruthy()
    expect(within(card).queryByRole('link', { name: /day rate/ })).toBeNull()
  })

  it("couldn't-check card explains the fix", async () => {
    await mount(SHOP())
    const card = (await within(await panel()).findAllByRole('article'))[2]!
    expect(within(card).getByText("Couldn't check")).toBeTruthy()
    expect(within(card).getByText(/whether a running copy can be replaced/)).toBeTruthy()
    expect(within(card).getByRole('button', { name: 'Answer question 5' })).toBeTruthy()
    // No numbers on a card that could not be checked.
    expect(within(card).queryByText(/likely/)).toBeNull()
  })

  it('mark as done for members, disabled with reason for viewers', async () => {
    const m = await mount(SHOP(), 'member')
    const card = (await within(await panel()).findAllByRole('article'))[0]!
    const button = within(card).getByRole('button', { name: 'Mark as done: Scheduled scaling for the daily and weekly shape' })
    expect((button as HTMLButtonElement).disabled).toBe(false)
    expect(within(card).getByText(/never changes anything in your account/)).toBeTruthy()
    await m.user.click(button)
    expect(m.done).toHaveBeenCalledWith(m.tenantId, expect.any(String), 'M14', 'w-shop-web', true)
    cleanup()
    localStorage.clear()
    const v = await mount(SHOP(), 'viewer')
    const vcard = (await within(await panel()).findAllByRole('article'))[0]!
    const vbutton = within(vcard).getByRole('button', { name: /^Mark as done/ }) as HTMLButtonElement
    expect(vbutton.disabled).toBe(true)
    expect(within(vcard).getByText('Only members and admins can mark a move as done.')).toBeTruthy()
    expect(v.done).not.toHaveBeenCalled()
  })

  it('a move that is done says so and can be undone', async () => {
    const view = SHOP()
    view.workloads[0]!.moves[0]!.done = true
    const m = await mount(view)
    const card = (await within(await panel()).findAllByRole('article'))[0]!
    expect(within(card).getByText('Done')).toBeTruthy()
    await m.user.click(within(card).getByRole('button', { name: /^Mark as not done/ }))
    expect(m.done).toHaveBeenCalledWith(m.tenantId, expect.any(String), 'M14', 'w-shop-web', false)
  })

  it('IaC copy button copies the rendered snippet', async () => {
    const m = await mount(SHOP())
    const card = (await within(await panel()).findAllByRole('article'))[0]!
    await m.user.click(within(card).getByText('Show the details'))
    expect(within(card).getByText(/AWS::AutoScaling::ScheduledAction/)).toBeTruthy()
    await m.user.click(within(card).getByRole('button', { name: 'Copy the template for Scheduled scaling for the daily and weekly shape' }))
    expect(await navigator.clipboard.readText()).toContain('AWS::AutoScaling::ScheduledAction')
    expect(await within(card).findByText('Copied')).toBeTruthy()
  })

  it("a clipboard that refuses shows \"Couldn't copy\" and no false 'Copied' (M6)", async () => {
    const m = await mount(SHOP())
    const card = (await within(await panel()).findAllByRole('article'))[0]!
    await m.user.click(within(card).getByText('Show the details'))
    vi.spyOn(navigator.clipboard, 'writeText').mockRejectedValue(new Error('denied'))
    await m.user.click(within(card).getByRole('button', { name: 'Copy the template for Scheduled scaling for the daily and weekly shape' }))
    expect(await within(card).findByText("Couldn't copy. Select the text and copy it by hand.")).toBeTruthy()
    expect(within(card).queryByText('Copied')).toBeNull()
  })

  it('the "Copied" timer is cleared when the card goes away (M6)', async () => {
    const m = await mount(SHOP())
    const card = (await within(await panel()).findAllByRole('article'))[0]!
    await m.user.click(within(card).getByText('Show the details'))
    // Remember the id of the 4-second "Copied" timer.
    const ids: unknown[] = []
    const real = globalThis.setTimeout
    vi.spyOn(globalThis, 'setTimeout').mockImplementation(((fn: () => void, ms?: number, ...a: unknown[]) => {
      const id = real(fn, ms, ...a)
      if (ms === 4000) ids.push(id)
      return id
    }) as typeof setTimeout)
    await m.user.click(within(card).getByRole('button', { name: 'Copy the template for Scheduled scaling for the daily and weekly shape' }))
    await within(card).findByText('Copied')
    const timerId = ids[ids.length - 1]
    const clear = vi.spyOn(globalThis, 'clearTimeout')
    cleanup()
    expect(clear).toHaveBeenCalledWith(timerId)
  })

  it('the template block uses the code colours the theme defines', async () => {
    const m = await mount(SHOP())
    const card = (await within(await panel()).findAllByRole('article'))[0]!
    await m.user.click(within(card).getByText('Show the details'))
    expectThemeColours(card.querySelector('pre')!)
  })

  it('details: six pillars with reasons, WA ids, steps, rollback and sources with dates', async () => {
    const m = await mount(SHOP())
    const card = (await within(await panel()).findAllByRole('article'))[0]!
    await m.user.click(within(card).getByText('Show the details'))
    const pillars = within(card).getByRole('table', { name: /six pillars/ })
    expect(within(pillars).getAllByRole('row')).toHaveLength(7)
    expect(within(pillars).getAllByText('Better').length).toBeGreaterThan(0)
    expect(within(card).getByText('COST06-BP03')).toBeTruthy()
    expect(within(card).getByRole('list', { name: 'Steps' })).toBeTruthy()
    expect(within(card).getByText(/Delete the two scheduled actions/)).toBeTruthy()
    expect(within(card).getByText(/Read on 18 Dec 2026/)).toBeTruthy()
  })

  it('effort is our estimate in engineer-days; confidence in words', async () => {
    await mount(SHOP())
    const card = (await within(await panel()).findAllByRole('article'))[0]!
    expect(within(card).getByText('1 engineer-day (between 0.5 and 2), our estimate')).toBeTruthy()
    expect(within(card).getByText('High confidence')).toBeTruthy()
  })

  it('shows nothing when the workspace has no deployment advice, and an empty list says so', async () => {
    await mount(new ApiError(404, 'Not available for this workspace.'))
    await screen.findByRole('heading', { level: 1 })
    await waitFor(() => expect(screen.queryByText('Loading…')).toBeNull())
    expect(screen.queryByRole('region', { name: 'Tune what you have' })).toBeNull()
    cleanup()
    localStorage.clear()
    const empty = SHOP()
    empty.workloads[0]!.moves = []
    empty.totals = null
    await mount(empty)
    expect(within(await panel()).getByText('No tune moves to show for this application yet.')).toBeTruthy()
  })

  it('is not asked, and shows nothing, when deployAdvice is off', async () => {
    const m = await mount(SHOP(), 'member', false, false)
    await screen.findByRole('heading', { level: 1 })
    await waitFor(() => expect(screen.queryByText('Loading…')).toBeNull())
    expect(screen.queryByRole('region', { name: 'Tune what you have' })).toBeNull()
    expect(m.api.getMoves).not.toHaveBeenCalled()
  })

  it('a server error is an error, not "off"', async () => {
    await mount(new ApiError(500, 'Request failed (500)'))
    expect((await screen.findByRole('alert')).textContent).toContain('Something went wrong. Try again.')
  })
})

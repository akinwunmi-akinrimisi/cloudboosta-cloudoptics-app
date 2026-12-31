import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, RouterProvider } from '@tanstack/react-router'
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { bannedIn } from '../../../scripts/check-bundle-size.mjs'
import free from '../../api/__fixtures__/billing.free.json'
import invoices from '../../api/__fixtures__/billing.invoices.json'
import preview from '../../api/__fixtures__/billing.preview.json'
import summary from '../../api/__fixtures__/billing.summary.json'
import { DemoApi } from '../../api/demo'
import type { Billing as BillingView, Invoice, PlanPreview, Role } from '../../api/types'
import { ApiProvider } from '../../app/context'
import { createAppRouter } from '../../app/router'
import { FEATURE_NAMES, UNAVAILABLE, bandNotice, changeLines, isCheckoutPage, planLines } from './words'

const FREE = free as BillingView
const PAID = summary as BillingView
const UPGRADE = preview as PlanPreview

async function mount({
  billing = true,
  role = 'admin' as Role,
  view = FREE,
  path = '/settings/billing',
  setup = (_api: DemoApi) => {},
} = {}) {
  const api = new DemoApi(0)
  await api.signIn('ada@example.com')
  const tenant = await api.createTenant({ name: 'Lagos Labs', countryCode: 'NG' })
  const getTenant = api.getTenant.bind(api)
  vi.spyOn(api, 'getTenant').mockImplementation(async (id) => ({ ...(await getTenant(id)), billing, role }))
  const me = api.me.bind(api)
  vi.spyOn(api, 'me').mockImplementation(async () => {
    const found = await me()
    return { ...found, memberships: found.memberships.map((m) => ({ ...m, role })) }
  })
  const getBilling = vi.spyOn(api, 'getBilling').mockResolvedValue(structuredClone(view))
  vi.spyOn(api, 'listInvoices').mockResolvedValue(structuredClone(invoices) as Invoice[])
  setup(api)
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const router = createAppRouter({ api, queryClient }, createMemoryHistory({ initialEntries: [path] }))
  render(
    <ApiProvider api={api}>
      <QueryClientProvider client={queryClient}>
        <RouterProvider router={router} />
      </QueryClientProvider>
    </ApiProvider>,
  )
  return { api, tenant, getBilling, router, user: userEvent.setup() }
}

describe('plan and billing page', () => {
  const assign = vi.fn()
  beforeEach(() => {
    localStorage.clear()
    vi.stubGlobal('location', { ...window.location, assign })
  })
  afterEach(() => {
    vi.unstubAllGlobals()
    assign.mockReset()
  })

  it('shows the plans with flat prices, the one-account limit, and goes to the provider’s page to pay', async () => {
    const { api, tenant, user } = await mount()
    expect(await screen.findByText('Cloud accounts: 0 of 1 used.')).toBeTruthy()
    expect(screen.getByText('Test mode: these prices are examples, and no real payment is taken.')).toBeTruthy()
    // A price is per month or year, formatted from the API's decimal string.
    expect(screen.getByText('£1.00 a month')).toBeTruthy()
    const start = vi.spyOn(api, 'startCheckout').mockResolvedValue({ checkoutId: 'c1', url: 'https://checkout.stripe.com/c/pay/cs_test_1' })
    await user.click(screen.getByRole('radio', { name: 'Yearly' }))
    await user.click(screen.getByRole('button', { name: 'Choose Growth' }))
    await waitFor(() => expect(assign).toHaveBeenCalledWith('https://checkout.stripe.com/c/pay/cs_test_1'))
    // The page names the plan, currency and interval; never an amount.
    expect(start).toHaveBeenCalledWith(tenant.id, { plan: 'growth', currency: 'GBP', interval: 'year' })
  })

  it('a launch price is read as its own words after the price', async () => {
    const view = structuredClone(FREE)
    view.plans[1]!.prices[0]!.partner = true
    await mount({ view })
    // A margin alone is not a space: screen readers would read "£1.00 a monthlaunch price".
    expect((await screen.findByText('launch price')).parentElement!.textContent).toBe('£1.00 a month launch price')
  })

  it('never sends the browser to a page that is not the payment provider’s', async () => {
    const { api, user } = await mount()
    vi.spyOn(api, 'startCheckout').mockResolvedValue({ checkoutId: 'c1', url: 'https://evil.example/pay' })
    await user.click(await screen.findByRole('button', { name: 'Choose Starter' }))
    expect(await screen.findByText(/was not on the payment provider’s site/)).toBeTruthy()
    expect(assign).not.toHaveBeenCalled()
  })

  it('on a paid plan: the renewal date, a change of plan, ending at the period end, and invoices', async () => {
    const { api, tenant, user } = await mount({ view: PAID })
    expect(await screen.findByText(/You are on Starter\. It renews on/)).toBeTruthy()
    const row = (await screen.findByText('ABCD-0001')).closest('tr') as HTMLElement
    expect(within(row).getByText('$1.00')).toBeTruthy()
    expect(within(row).getByText('Paid')).toBeTruthy()
    const later: PlanPreview = { ...UPGRADE, when: 'period_end', amountDue: '0.00', prorationDate: null, startsAt: '2027-01-16T09:00:00Z' }
    vi.spyOn(api, 'previewChange').mockResolvedValue(later)
    const change = vi.spyOn(api, 'changePlan').mockResolvedValue({ ...PAID, scheduledChange: { plan: 'growth', startsAt: '2027-01-16T09:00:00Z' } })
    await user.click(screen.getByRole('button', { name: 'Change to Growth' }))
    await user.click(await screen.findByRole('button', { name: 'Confirm the change' }))
    expect(change).toHaveBeenCalledWith(tenant.id, 'growth', null)
    expect(await screen.findByText('Growth starts on 16 January 2027.')).toBeTruthy()
    const cancel = vi.spyOn(api, 'cancelPlan').mockResolvedValue({ ...PAID, cancelAtPeriodEnd: true })
    await user.click(screen.getByRole('button', { name: 'End my plan at the end of the period' }))
    expect(cancel).toHaveBeenCalledWith(tenant.id)
    expect(await screen.findByRole('button', { name: 'Keep my plan' })).toBeTruthy()
    // The plan you have cannot be bought again.
    expect(screen.getByText('Your plan')).toBeTruthy()
  })

  it('a yearly subscriber sees the plans at yearly prices, with no period to choose', async () => {
    await mount({ view: { ...PAID, interval: 'year' } })
    expect(await screen.findByText('$20.00 a year')).toBeTruthy()
    expect(screen.queryByText('$2.00 a month')).toBeNull()
    expect(screen.queryByRole('radio', { name: 'Monthly' })).toBeNull()
  })

  it('a change is confirmed with the server’s preview before it is made, and can be taken back', async () => {
    const { api, tenant, user } = await mount({ view: PAID })
    const ask = vi.spyOn(api, 'previewChange').mockResolvedValue(UPGRADE)
    const change = vi.spyOn(api, 'changePlan').mockResolvedValue({ ...PAID, plan: 'growth', effectivePlan: 'growth' })
    await user.click(await screen.findByRole('button', { name: 'Change to Growth' }))
    expect(ask).toHaveBeenCalledWith(tenant.id, 'growth')
    // WCAG 2.2 SC 3.3.4: the amount is shown, and the focus moves to the step, before anything is charged.
    const heading = await screen.findByRole('heading', { name: 'Change to Growth?' })
    await waitFor(() => expect(document.activeElement).toBe(heading))
    expect(screen.getByText(/^You pay \$0\.67 now for the rest of this period, then \$2\.00 a month from/)).toBeTruthy()
    expect(change).not.toHaveBeenCalled()
    await user.click(screen.getByRole('button', { name: 'Go back' }))
    expect(screen.queryByRole('heading', { name: 'Change to Growth?' })).toBeNull()
    expect(change).not.toHaveBeenCalled()
    // Confirmed: the change uses the preview's proration date, so the charge is the amount shown.
    await user.click(screen.getByRole('button', { name: 'Change to Growth' }))
    await user.click(await screen.findByRole('button', { name: 'Confirm the change' }))
    expect(change).toHaveBeenCalledWith(tenant.id, 'growth', UPGRADE.prorationDate)
    await waitFor(() => expect(screen.queryByRole('heading', { name: 'Change to Growth?' })).toBeNull())
  })

  it('“Go back” returns the focus to the plan button that opened the step (WCAG 2.2 SC 2.4.3)', async () => {
    const { api, user } = await mount({ view: PAID })
    vi.spyOn(api, 'previewChange').mockResolvedValue({ ...UPGRADE, plan: 'scale' })
    await user.click(await screen.findByRole('button', { name: 'Change to Scale' }))
    const heading = await screen.findByRole('heading', { name: 'Change to Scale?' })
    await waitFor(() => expect(document.activeElement).toBe(heading))
    await user.click(screen.getByRole('button', { name: 'Go back' }))
    expect(screen.queryByRole('heading', { name: 'Change to Scale?' })).toBeNull()
    expect(document.activeElement).toBe(screen.getByRole('button', { name: 'Change to Scale' }))
  })

  it('a plan that has ended with paid time left offers nothing the API would refuse, and says why', async () => {
    const ended: BillingView = {
      ...PAID,
      status: 'canceled',
      plans: PAID.plans.map((p) => ({ ...p, unavailable: p.plan === 'starter' ? 'current' : p.plan === 'free' ? null : 'ending' })),
    }
    await mount({ view: ended })
    expect(await screen.findAllByText('Not while your plan is set to end')).toHaveLength(2)
    expect(screen.queryByRole('button', { name: /^(Choose|Change to) / })).toBeNull()
  })

  it('the billing period is one labelled group of radio buttons', async () => {
    await mount()
    const group = await screen.findByRole('group', { name: 'Billing period' })
    expect(within(group).getAllByRole('radio').map((r) => r.closest('label')?.textContent)).toEqual(['Monthly', 'Yearly'])
  })

  it('back from the payment page, reads the checkout once', async () => {
    const id = '00000000-0000-4000-8000-000000000001'
    const refresh = vi.fn().mockResolvedValue(PAID)
    const { tenant } = await mount({
      path: `/settings/billing?checkout=${id}`,
      setup: (api) => vi.spyOn(api, 'refreshCheckout').mockImplementation(refresh),
    })
    await waitFor(() => expect(refresh).toHaveBeenCalledWith(tenant.id, id))
    expect(await screen.findByText(/You are on Starter/)).toBeTruthy()
    expect(refresh).toHaveBeenCalledTimes(1)
  })

  it('members see no billing, and nothing is asked of the API', async () => {
    const { getBilling } = await mount({ role: 'member' })
    expect(await screen.findByText('Only workspace admins can see plans and billing.')).toBeTruthy()
    const nav = screen.getByRole('navigation', { name: 'Settings' })
    expect(within(nav).queryByRole('link', { name: 'Plan and billing' })).toBeNull()
    expect(getBilling).not.toHaveBeenCalled()
  })

  it('the Settings link shows only while billing is on, and only to admins', async () => {
    await mount({ path: '/settings' })
    const nav = await screen.findByRole('navigation', { name: 'Settings' })
    expect(await within(nav).findByRole('link', { name: 'Plan and billing' })).toBeTruthy()
  })

  it('with billing off the page itself asks nothing of the API', async () => {
    const { getBilling } = await mount({ billing: false })
    expect(await screen.findByText('Plans and billing are not available yet.')).toBeTruthy()
    expect(getBilling).not.toHaveBeenCalled()
  })

  it('with billing off there is no link and no request', async () => {
    const { getBilling } = await mount({ billing: false, path: '/settings' })
    const nav = await screen.findByRole('navigation', { name: 'Settings' })
    await screen.findByRole('heading', { name: 'Settings' })
    expect(within(nav).queryByRole('link', { name: 'Plan and billing' })).toBeNull()
    expect(getBilling).not.toHaveBeenCalled()
  })
})

describe('billing words', () => {
  it('a band over the plan is a notice for the next cycle, never a cut', () => {
    const over = { ...FREE, band: { averageUsd: '3100.50', months: 3, plan: 'starter' as const, over: true, appliesFrom: '2027-01-01' } }
    expect(bandNotice(over)).toBe(
      'Your AWS spend over the last 3 months averages $3,100.50 a month, which is in the Starter band. Nothing changes now. From 1 January 2027, plans below Starter cannot be chosen.',
    )
    expect(bandNotice(FREE)).toBeNull()
  })

  it('past due, a kept plan, a design partner and the naira lock are said plainly', () => {
    const lines = planLines({
      ...PAID,
      status: 'past_due',
      pastDueUntil: '2027-01-30T00:00:00Z',
      keptPlan: 'growth',
      keptUntil: '2027-01-16T09:00:00Z',
      designPartner: true,
      designPartnerUntil: '2027-06-30',
      nairaPriceLockedUntil: '2027-12-16T09:00:00Z',
    })
    expect(lines).toEqual([
      'As a design partner you have every feature for free during the beta, until 30 June 2027.',
      'We could not take the last payment for Starter. You keep it until 30 January 2027; pay the open invoice to carry on.',
      'You keep Growth until 16 January 2027, the end of the period you paid for.',
      'Your naira price is fixed until 16 December 2027.',
    ])
  })

  it('a change waiting for the period end charges nothing now and says when', () => {
    const later: PlanPreview = { ...UPGRADE, when: 'period_end', amountDue: '0.00', prorationDate: null, startsAt: '2027-01-16T09:00:00Z' }
    expect(changeLines(PAID, later)).toEqual(['Nothing is charged now. Growth starts on 16 January 2027, at $2.00 a month.', 'You keep Starter until then.'])
    expect(planLines({ ...PAID, changePending: true })).toContain('A plan change is being made. This page shows it once the payment provider confirms it.')
  })

  it('every reason a plan cannot be chosen is said in words', () => {
    expect(Object.keys(UNAVAILABLE).sort()).toEqual(
      ['below_band', 'change_pending', 'change_scheduled', 'current', 'deleting', 'ending', 'no_price', 'past_due'].sort(),
    )
    expect(bannedIn(Object.values(UNAVAILABLE).join(' '))).toEqual([])
  })

  it('every feature has a name, and no customer word is banned', () => {
    const features = new Set([...FREE.plans, ...PAID.plans].flatMap((p) => p.features))
    for (const f of features) expect(FEATURE_NAMES[f]).toBeTruthy()
    expect(bannedIn(JSON.stringify(FEATURE_NAMES) + planLines(PAID).join(' ') + planLines(FREE).join(' '))).toEqual([])
  })

  it('only the providers’ own https pages count as checkout pages', () => {
    expect(isCheckoutPage('https://checkout.stripe.com/c/pay/cs_test_1')).toBe(true)
    expect(isCheckoutPage('https://checkout.paystack.com/abc')).toBe(true)
    expect(isCheckoutPage('http://checkout.stripe.com/c/pay')).toBe(false)
    expect(isCheckoutPage('https://checkout.stripe.com.evil.example/')).toBe(false)
    expect(isCheckoutPage('javascript:alert(1)')).toBe(false)
    expect(isCheckoutPage('not a url')).toBe(false)
  })
})

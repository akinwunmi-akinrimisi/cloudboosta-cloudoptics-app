// The 4a-BILL captures (ADR-032), written by the API's own test
// (apps/api/tests/test_billing_routes.py::test_paid_sign_up_end_to_end_with_stripe): each parses
// as the type the billing page declares, field for field.
//   - billing.free.json: the workspace before it pays (Free, prices asked for in GBP)
//   - billing.summary.json: the same workspace on Starter, paid through Stripe (test mode)
//   - billing.invoices.json: the paid invoice
//   - billing.checkout.json: a started checkout
// and by apps/api/tests/test_billing_lifecycle.py::test_a_stripe_upgrade_preview_is_what_is_charged:
//   - billing.preview.json: what a Stripe upgrade will charge now, shown before it is confirmed
import { describe, expect, it } from 'vitest'

import checkout from './__fixtures__/billing.checkout.json'
import free from './__fixtures__/billing.free.json'
import invoices from './__fixtures__/billing.invoices.json'
import preview from './__fixtures__/billing.preview.json'
import summary from './__fixtures__/billing.summary.json'
import { type Shape, mismatch } from './captureShape'

const PLAN: Shape = { oneOf: ['free', 'starter', 'growth', 'scale'] }
const PAID: Shape = { oneOf: ['starter', 'growth', 'scale'] }
const CURRENCY: Shape = { oneOf: ['USD', 'GBP', 'NGN'] }
const INTERVAL: Shape = { oneOf: ['month', 'year'] }

export const BILLING: Shape = {
  plan: PLAN,
  effectivePlan: PLAN,
  status: { oneOf: ['free', 'trialing', 'active', 'past_due', 'canceled'] },
  provider: { oneOf: ['stripe', 'paystack', null] },
  currency: CURRENCY,
  interval: { oneOf: ['month', 'year', null] },
  periodEnd: 'string|null',
  cancelAtPeriodEnd: 'boolean',
  keptPlan: { oneOf: ['free', 'starter', 'growth', 'scale', null] },
  keptUntil: 'string|null',
  pastDueUntil: 'string|null',
  scheduledChange: { either: ['null', { plan: PAID, startsAt: 'string|null' }] },
  changePending: 'boolean',
  designPartner: 'boolean',
  designPartnerUntil: 'string|null',
  nairaPriceLockedUntil: 'string|null',
  checkoutOpen: 'boolean',
  band: { averageUsd: 'string', months: 'number', plan: PLAN, over: 'boolean', appliesFrom: 'string|null' },
  limits: { cloudAccounts: 'number|null', cloudAccountsUsed: 'number' },
  plans: [
    {
      plan: PLAN,
      features: ['string'],
      prices: [{ amount: 'string', currency: CURRENCY, interval: INTERVAL, partner: 'boolean' }],
      unavailable: {
        oneOf: ['current', 'deleting', 'past_due', 'ending', 'change_scheduled', 'change_pending', 'below_band', 'no_price', null],
      },
    },
  ],
  placeholderPrices: 'boolean',
}

export const PREVIEW: Shape = {
  plan: PAID,
  upgrade: 'boolean',
  when: { oneOf: ['now', 'period_end'] },
  amountDue: 'string',
  newAmount: 'string',
  currency: CURRENCY,
  prorationDate: 'number|null',
  startsAt: 'string|null',
}

export const INVOICES: Shape = [
  {
    provider: { oneOf: ['stripe', 'paystack'] },
    ref: 'string',
    number: 'string|null',
    status: { oneOf: ['draft', 'open', 'paid', 'uncollectible', 'void', 'failed'] },
    currency: CURRENCY,
    amountDue: 'string',
    amountPaid: 'string',
    periodStart: 'string|null',
    periodEnd: 'string|null',
    issuedAt: 'string',
  },
]

describe('4a-BILL captures', () => {
  it('parse as the declared types: a paid summary, a Free summary, invoices and a checkout', () => {
    expect(mismatch(summary, BILLING)).toBeNull()
    expect(mismatch(free, BILLING)).toBeNull()
    expect(mismatch(invoices, INVOICES)).toBeNull()
    expect(mismatch(checkout, { checkoutId: 'string', url: 'string' })).toBeNull()
    expect(mismatch(preview, PREVIEW)).toBeNull()
  })

  it('a Stripe upgrade preview says what is charged now, and the date the change must use', () => {
    expect([preview.plan, preview.upgrade, preview.when, preview.currency]).toEqual(['growth', true, 'now', 'USD'])
    expect(typeof preview.prorationDate).toBe('number')
    expect(mismatch({ ...preview, amountDue: 67 }, PREVIEW)).toMatch(/amountDue/)
  })

  it('amounts are decimal strings, never numbers, and the checkout page is the provider’s', () => {
    expect(mismatch({ ...summary, plans: [{ ...summary.plans[1]!, prices: [{ ...summary.plans[1]!.prices[0]!, amount: 1 }] }] }, BILLING)).toMatch(/amount/)
    expect(mismatch([{ ...invoices[0]!, amountDue: 100 }], INVOICES)).toMatch(/amountDue/)
    expect(new URL(checkout.url).hostname).toBe('checkout.stripe.com')
  })

  it('the Free summary has the one-account limit and no plan details', () => {
    expect(free.limits).toEqual({ cloudAccounts: 1, cloudAccountsUsed: 0 })
    expect([free.plan, free.status, free.provider, free.periodEnd]).toEqual(['free', 'free', null, null])
    expect(summary.limits.cloudAccounts).toBeNull()
  })
})

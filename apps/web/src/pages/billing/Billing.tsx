import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useEffect, useRef, useState } from 'react'

import { useApi } from '../../app/context'
import type {
  Billing as BillingView,
  BillingCurrency,
  BillingInterval,
  Invoice,
  PaidPlan,
  Plan,
  PlanOffer,
  PlanPreview,
  PlanUnavailable,
} from '../../api/types'
import { ApiError } from '../../api/types'
import { Alert, Button, Card } from '../../components/ui'
import { formatAmount } from '../../lib/money'
import { SettingsLayout } from '../SettingsNav'
import { useWorkspace } from '../Workspace'

// Plans and billing (PRD v2 4a, ADR-032): admins only, while billing is on. Paying happens on
// Stripe's or Paystack's own page (the browser goes there), so card details never pass through
// Cloudoptics. Amounts arrive as decimal strings, already rounded by the API; this page only
// formats them.

export const PLAN_NAMES: Record<Plan, string> = { free: 'Free', starter: 'Starter', growth: 'Growth', scale: 'Scale' }

export const FEATURE_NAMES: Record<string, string> = {
  cost_views: 'Cost views',
  guardrail_check: 'Budget guardrail check',
  credits_countdown: 'Credits countdown',
  weekly_review: 'Weekly review',
  email_alerts: 'Email alerts',
  unlimited_cloud_accounts: 'Unlimited cloud accounts',
  all_recommendations: 'All recommendations',
  exchange_rate_truth: 'Exchange-rate truth',
  slack_teams: 'Slack and Teams alerts',
  cost_map: 'Application cost map',
  deployment_advice: 'Deployment advice',
  spike_warning: 'Early spike warning',
  whatsapp: 'WhatsApp alerts',
  jira: 'Jira',
  single_sign_on: 'Single sign-on',
  priority_support: 'Priority support',
  naira_price_lock: 'Annual naira price lock',
}

const CURRENCIES: BillingCurrency[] = ['USD', 'GBP', 'NGN']
// Why the API would refuse a plan, said instead of a button it would refuse (review round 1).
export const UNAVAILABLE: Record<PlanUnavailable, string> = {
  current: 'Your plan',
  deleting: 'Not while the workspace is being deleted',
  past_due: 'Pay the open invoice first',
  ending: 'Not while your plan is set to end',
  change_scheduled: 'A change is already waiting to start',
  change_pending: 'A change is being made',
  below_band: 'Below your spend band',
  no_price: 'Not sold in this currency yet',
}
const INVOICE_STATUS: Record<Invoice['status'], string> = {
  draft: 'Draft',
  open: 'Not paid yet',
  paid: 'Paid',
  uncollectible: 'Not paid',
  void: 'Cancelled',
  failed: 'Payment failed',
}

/** Only the payment providers' own pages (the API checks this too). */
export function isCheckoutPage(url: string): boolean {
  try {
    const u = new URL(url)
    return u.protocol === 'https:' && ['checkout.stripe.com', 'checkout.paystack.com'].includes(u.hostname)
  } catch {
    return false
  }
}

const day = (iso: string) => new Date(iso).toLocaleDateString('en-GB', { day: 'numeric', month: 'long', year: 'numeric' })
const problem = (e: unknown) => (e instanceof ApiError ? e.message : 'Something went wrong. Try again.')

/** What the workspace has now, in plain words. */
export function planLines(b: BillingView): string[] {
  const name = PLAN_NAMES[b.plan]
  const lines: string[] = []
  if (b.designPartner) {
    lines.push(`As a design partner you have every feature for free during the beta${b.designPartnerUntil ? `, until ${day(b.designPartnerUntil)}` : ''}.`)
  }
  if (b.status === 'free') lines.push('You are on the Free plan.')
  else if (b.status === 'past_due') {
    lines.push(`We could not take the last payment for ${name}. You keep it${b.pastDueUntil ? ` until ${day(b.pastDueUntil)}` : ''}; pay the open invoice to carry on.`)
  } else if (b.status === 'canceled' || b.cancelAtPeriodEnd) {
    lines.push(b.periodEnd ? `${name} ends on ${day(b.periodEnd)}. Nothing more is charged.` : `${name} has ended.`)
  } else lines.push(b.periodEnd ? `You are on ${name}. It renews on ${day(b.periodEnd)}.` : `You are on ${name}.`)
  if (b.keptPlan && b.keptUntil) lines.push(`You keep ${PLAN_NAMES[b.keptPlan]} until ${day(b.keptUntil)}, the end of the period you paid for.`)
  if (b.changePending) lines.push('A plan change is being made. This page shows it once the payment provider confirms it.')
  if (b.scheduledChange) {
    const when = b.scheduledChange.startsAt ? ` on ${day(b.scheduledChange.startsAt)}` : ' at your next payment'
    lines.push(`${PLAN_NAMES[b.scheduledChange.plan]} starts${when}.`)
  }
  if (b.nairaPriceLockedUntil) lines.push(`Your naira price is fixed until ${day(b.nairaPriceLockedUntil)}.`)
  if (b.limits.cloudAccounts !== null) lines.push(`Cloud accounts: ${b.limits.cloudAccountsUsed} of ${b.limits.cloudAccounts} used.`)
  return lines
}

/** Going over a spend band never cuts anything mid-month (PRD section 7). */
export function bandNotice(b: BillingView): string | null {
  if (!b.band.over) return null
  const band = PLAN_NAMES[b.band.plan]
  const from = b.band.appliesFrom ? `From ${day(b.band.appliesFrom)}` : 'From your next payment'
  return `Your AWS spend over the last ${b.band.months} months averages ${formatAmount(b.band.averageUsd, 'USD')} a month, which is in the ${band} band. Nothing changes now. ${from}, plans below ${band} cannot be chosen.`
}

/** What a plan change will do, in plain words, from the server's preview (WCAG 2.2 SC 3.3.4). */
export function changeLines(b: BillingView, p: PlanPreview): string[] {
  const interval = b.interval ?? 'month'
  const price = `${formatAmount(p.newAmount, p.currency)} a ${interval}`
  if (p.when === 'now') {
    const then = b.periodEnd ? `, then ${price} from ${day(b.periodEnd)}` : `, then ${price}`
    return [
      `You pay ${formatAmount(p.amountDue, p.currency)} now for the rest of this period${then}.`,
      `${PLAN_NAMES[p.plan]} starts as soon as this payment goes through.`,
    ]
  }
  const when = p.startsAt ? `on ${day(p.startsAt)}` : 'at your next payment'
  return [`Nothing is charged now. ${PLAN_NAMES[p.plan]} starts ${when}, at ${price}.`, `You keep ${PLAN_NAMES[b.plan]} until then.`]
}

function ConfirmChange({
  billing,
  preview,
  busy,
  onConfirm,
  onBack,
}: {
  billing: BillingView
  preview: PlanPreview
  busy: boolean
  onConfirm: () => void
  onBack: () => void
}) {
  const heading = useRef<HTMLHeadingElement>(null)
  // The confirm step takes the focus, so a keyboard or screen reader user lands on it.
  useEffect(() => heading.current?.focus(), [])
  return (
    <Card className="flex flex-col gap-2 p-4">
      <h2 ref={heading} tabIndex={-1} className="font-semibold">
        Change to {PLAN_NAMES[preview.plan]}?
      </h2>
      {changeLines(billing, preview).map((line) => (
        <p key={line} className="text-sm">
          {line}
        </p>
      ))}
      <div className="mt-2 flex gap-2">
        <Button disabled={busy} onClick={onConfirm}>
          Confirm the change
        </Button>
        <Button variant="secondary" disabled={busy} onClick={onBack}>
          Go back
        </Button>
      </div>
    </Card>
  )
}

function PlanCard({
  offer,
  previous,
  currency,
  interval,
  subscribed,
  busy,
  onChoose,
  buttonRef,
}: {
  offer: PlanOffer
  previous: PlanOffer | undefined
  currency: BillingCurrency
  interval: BillingInterval
  subscribed: boolean
  busy: boolean
  onChoose: (plan: PaidPlan) => void
  buttonRef: (button: HTMLButtonElement | null) => void
}) {
  const price = offer.prices.find((p) => p.interval === interval)
  const added = offer.features.filter((f) => !previous?.features.includes(f))
  return (
    <Card className="flex flex-col gap-2 p-4">
      <h3 className="font-semibold">{PLAN_NAMES[offer.plan]}</h3>
      <p className="text-lg">
        {offer.plan === 'free' ? 'Free' : price ? `${formatAmount(price.amount, currency)} a ${interval}` : '—'}
        {price?.partner && <span className="ml-2 text-sm text-secondary">launch price</span>}
      </p>
      <p className="text-sm text-secondary">{previous ? `Everything in ${PLAN_NAMES[previous.plan]}, plus:` : 'Includes:'}</p>
      <ul className="list-disc pl-5 text-sm">
        {added.map((f) => (
          <li key={f}>{FEATURE_NAMES[f] ?? f}</li>
        ))}
      </ul>
      {offer.plan !== 'free' &&
        (offer.unavailable ? (
          <p className="text-sm text-secondary">{UNAVAILABLE[offer.unavailable]}</p>
        ) : (
          <Button ref={buttonRef} disabled={busy || !price} onClick={() => onChoose(offer.plan as PaidPlan)}>
            {subscribed ? `Change to ${PLAN_NAMES[offer.plan]}` : `Choose ${PLAN_NAMES[offer.plan]}`}
          </Button>
        ))}
    </Card>
  )
}

function Invoices({ tenantId }: { tenantId: string }) {
  const api = useApi()
  const invoices = useQuery({ queryKey: ['billing-invoices', tenantId], queryFn: () => api.listInvoices(tenantId) })
  if (!invoices.data || invoices.data.length === 0) return <p className="text-sm text-secondary">No invoices yet.</p>
  return (
    <table className="w-full text-left text-sm">
      <thead>
        <tr className="text-secondary">
          <th className="py-1 font-normal">Date</th>
          <th className="py-1 font-normal">Invoice</th>
          <th className="py-1 font-normal">Amount</th>
          <th className="py-1 font-normal">Status</th>
        </tr>
      </thead>
      <tbody>
        {invoices.data.map((i) => (
          <tr key={`${i.provider}-${i.ref}`} className="border-t border-border">
            <td className="py-1">{day(i.issuedAt)}</td>
            <td className="py-1">{i.number ?? '—'}</td>
            <td className="py-1">{formatAmount(i.amountDue, i.currency)}</td>
            <td className="py-1">{INVOICE_STATUS[i.status]}</td>
          </tr>
        ))}
      </tbody>
    </table>
  )
}

export function Billing({ checkout }: { checkout?: string }) {
  const api = useApi()
  const queryClient = useQueryClient()
  const { me, tenantId, tenant } = useWorkspace()
  const role = me?.memberships.find((m) => m.tenantId === tenantId)?.role
  const on = role === 'admin' && tenant.data?.billing === true && tenantId !== null
  const [currency, setCurrency] = useState<BillingCurrency | undefined>(undefined)
  const [period, setPeriod] = useState<BillingInterval>('month')
  const key = ['billing', tenantId, currency]
  const billing = useQuery({ queryKey: key, queryFn: () => api.getBilling(tenantId as string, currency), enabled: on })
  const settle = (b: BillingView) => {
    queryClient.setQueryData(key, b)
    void queryClient.invalidateQueries({ queryKey: ['billing-invoices', tenantId] })
  }
  const back = useMutation({ mutationFn: (id: string) => api.refreshCheckout(tenantId as string, id), onSuccess: settle })
  const { mutate: refresh } = back
  // Back from the payment page: read the checkout now rather than wait for its webhook.
  useEffect(() => {
    if (on && checkout) refresh(checkout)
  }, [on, checkout, refresh])
  const pay = useMutation({
    mutationFn: async (plan: PaidPlan) => {
      const started = await api.startCheckout(tenantId as string, { plan, currency: billing.data?.currency ?? 'USD', interval: period })
      if (!isCheckoutPage(started.url)) throw new ApiError(502, 'The payment page was not on the payment provider’s site. Nothing was charged.')
      return started
    },
    onSuccess: (started) => window.location.assign(started.url),
  })
  // A change is shown first (the server's preview) and made only once confirmed (WCAG 2.2 SC 3.3.4).
  const [review, setReview] = useState<PlanPreview | null>(null)
  // Each plan's button, so "Go back" returns the focus to the one that opened the step (WCAG 2.2 SC 2.4.3).
  const planButtons = useRef(new Map<string, HTMLButtonElement>())
  const preview = useMutation({ mutationFn: (plan: PaidPlan) => api.previewChange(tenantId as string, plan), onSuccess: setReview })
  const change = useMutation({
    mutationFn: (p: PlanPreview) => api.changePlan(tenantId as string, p.plan, p.prorationDate),
    onSuccess: (b: BillingView) => {
      setReview(null)
      settle(b)
    },
  })
  const end = useMutation({
    mutationFn: (keep: boolean) => (keep ? api.resumePlan(tenantId as string) : api.cancelPlan(tenantId as string)),
    onSuccess: settle,
  })
  const b = billing.data
  const subscribed = b !== undefined && b.status !== 'free' && b.status !== 'canceled'
  const failed = [pay, preview, change, end, back].find((m) => m.isError)
  const busy = pay.isPending || preview.isPending || change.isPending || end.isPending
  return (
    <div className="flex flex-col gap-6">
      <div>
        <h1 className="text-2xl font-semibold">Plan and billing</h1>
        <p className="text-sm text-secondary">Your plan, what it costs and your invoices. You pay on Stripe’s or Paystack’s own page.</p>
      </div>
      <SettingsLayout current="billing" role={role} billing={tenant.data?.billing === true}>
        {!on && role !== undefined && tenant.data && (
          <p className="text-sm text-secondary">
            {role === 'admin' ? 'Plans and billing are not available yet.' : 'Only workspace admins can see plans and billing.'}
          </p>
        )}
        {on && billing.isError && <Alert tone="error">{problem(billing.error)}</Alert>}
        {b && (
          <>
            {b.placeholderPrices && <Alert tone="warning">Test mode: these prices are examples, and no real payment is taken.</Alert>}
            {failed && <Alert tone="error">{problem(failed.error)}</Alert>}
            {back.isSuccess && b.status === 'free' && <Alert tone="info">We have not seen your payment yet. This page shows it once the payment provider confirms it.</Alert>}
            <Card className="flex flex-col gap-1 p-4">
              {planLines(b).map((line) => (
                <p key={line} className="text-sm">
                  {line}
                </p>
              ))}
              {subscribed && (
                <div className="mt-2">
                  <Button variant="secondary" disabled={busy} onClick={() => end.mutate(b.cancelAtPeriodEnd)}>
                    {b.cancelAtPeriodEnd ? 'Keep my plan' : 'End my plan at the end of the period'}
                  </Button>
                </div>
              )}
            </Card>
            {review && (
              <ConfirmChange
                billing={b}
                preview={review}
                busy={busy}
                onConfirm={() => change.mutate(review)}
                onBack={() => {
                  planButtons.current.get(review.plan)?.focus()
                  setReview(null)
                  change.reset()
                }}
              />
            )}
            {bandNotice(b) && <Alert tone="info">{bandNotice(b)}</Alert>}
            <div className="flex flex-wrap items-center gap-3 text-sm">
              {!subscribed && (
                <label className="flex items-center gap-2">
                  Pay in
                  <select
                    className="h-9 rounded-sm border border-border-strong bg-surface-1 px-2"
                    value={b.currency}
                    onChange={(e) => setCurrency(e.target.value as BillingCurrency)}
                  >
                    {CURRENCIES.map((c) => (
                      <option key={c}>{c}</option>
                    ))}
                  </select>
                </label>
              )}
              {!subscribed && (
                // One labelled group (WCAG technique H71: fieldset and legend for radio buttons).
                <fieldset className="flex flex-wrap items-center gap-3">
                  <legend className="float-left mr-1">Billing period</legend>
                  {(['month', 'year'] as const).map((i) => (
                    <label key={i} className="flex items-center gap-1">
                      <input type="radio" name="interval" checked={period === i} onChange={() => setPeriod(i)} />
                      {i === 'month' ? 'Monthly' : 'Yearly'}
                    </label>
                  ))}
                </fieldset>
              )}
            </div>
            <div className="grid gap-4 md:grid-cols-2 xl:grid-cols-4">
              {b.plans.map((offer, n) => (
                <PlanCard
                  key={offer.plan}
                  offer={offer}
                  previous={b.plans[n - 1]}
                  currency={b.currency}
                  interval={subscribed ? (b.interval ?? 'month') : period}
                  subscribed={subscribed}
                  busy={busy}
                  onChoose={(plan) => (subscribed ? preview.mutate(plan) : pay.mutate(plan))}
                  buttonRef={(button) => {
                    if (button) planButtons.current.set(offer.plan, button)
                    else planButtons.current.delete(offer.plan)
                  }}
                />
              ))}
            </div>
            <h2 className="text-lg font-semibold">Invoices</h2>
            <Invoices tenantId={tenantId as string} />
          </>
        )}
      </SettingsLayout>
    </div>
  )
}

import type {
  Billing as BillingView,
  BillingCurrency,
  Invoice,
  Plan,
  PlanPreview,
  PlanUnavailable,
} from '../../api/types'
import { ApiError } from '../../api/types'
import { formatAmount } from '../../lib/money'

// The plans and billing page's words (PRD v2 4a, ADR-032), apart from the page so that its lazy
// chunk exports only the page: a module loaded with import() keeps every export it has, and the
// app's JS budget (scripts/check-bundle-size.mjs) counts them. Amounts arrive as decimal
// strings, already rounded by the API; these only format them.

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

export const CURRENCIES: BillingCurrency[] = ['USD', 'GBP', 'NGN']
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
export const INVOICE_STATUS: Record<Invoice['status'], string> = {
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

/** "29 January 2027" (en-GB's long date: day, month in words, year). */
export const day = (iso: string) => new Date(iso).toLocaleDateString('en-GB', { dateStyle: 'long' })
export const problem = (e: unknown) => (e instanceof ApiError ? e.message : 'Something went wrong. Try again.')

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
